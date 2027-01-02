# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import re
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from itertools import batched, chain
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    NotRequired,
    TypedDict,
    TypeVar,
    cast,
    overload,
)
from urllib.parse import quote as urlquote
from urllib.parse import urlparse

import regex
from celery import current_task, uuid
from celery.result import AsyncResult
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import (
    ImproperlyConfigured,
    ObjectDoesNotExist,
    ValidationError,
)
from django.core.validators import MaxValueValidator, URLValidator
from django.db import IntegrityError, models, router, transaction
from django.db.models import Case, F, Func, Q, Value, When
from django.db.models.functions import MD5, Upper
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.template import TemplateSyntaxError
from django.utils.functional import cached_property
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.text import format_lazy
from django.utils.timezone import localtime, now
from django.utils.translation import gettext, gettext_lazy, ngettext, pgettext
from weblate_language_data.ambiguous import AMBIGUOUS

from weblate.auth.bots import InternalBot
from weblate.checks.flags import Flags
from weblate.checks.models import CHECKS
from weblate.formats.base import BilingualUpdateMixin
from weblate.formats.models import FILE_FORMATS
from weblate.lang.models import Language, get_default_lang
from weblate.memory.tasks import (
    MemoryUpdatePayload,
    import_memory,
    schedule_memory_updates,
    update_memory_bulk,
)
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.base import AlertSeverity
from weblate.trans.alerts.registry import (
    get_alert_class,
    get_import_alerts,
    update_alerts,
)
from weblate.trans.alerts.vcs import RepositoryChanges
from weblate.trans.defines import (
    BRANCH_LENGTH,
    CATEGORY_DEPTH,
    COMPONENT_NAME_LENGTH,
    FILENAME_LENGTH,
    PROJECT_NAME_LENGTH,
    REPO_LENGTH,
)
from weblate.trans.exceptions import (
    FileParseError,
    InvalidTemplateError,
    is_expected_parse_error,
)
from weblate.trans.fields import RegexField
from weblate.trans.file_format_params import (
    FILE_FORMATS_PARAMS,
    get_effective_params_for_file_format,
    get_encoding_param,
)
from weblate.trans.inherited_settings import (
    HUGE_INHERITABLE_SETTINGS,
    INHERITABLE_COMPONENT_SETTINGS,
    LANGUAGE_CODE_STYLE_CHOICES,
    NEW_LANG_CHOICES,
    InheritableLanguageSetting,
    InheritableListSetting,
    InheritableStringSetting,
    apply_create_inheritance_defaults,
    get_inherit_field_name,
    should_disable_inheritance,
)
from weblate.trans.mixins import (
    CacheKeyMixin,
    ComponentCategoryMixin,
    LockMixin,
    PathMixin,
    RepositoryPathError,
)
from weblate.trans.models.alert import Alert
from weblate.trans.models.audit import log_setting_changes, should_track_field
from weblate.trans.models.change import Change
from weblate.trans.models.label import Label
from weblate.trans.models.pending import PendingUnitChange
from weblate.trans.models.source import source_operation_method, source_project_gate
from weblate.trans.models.translation import Translation
from weblate.trans.models.unit import Unit
from weblate.trans.models.variant import Variant
from weblate.trans.removal import defer_alert_update, is_removed_component
from weblate.trans.repository_context import repository_changes
from weblate.trans.signals import (
    component_post_update,
    translation_post_add,
    vcs_post_commit,
    vcs_post_push,
    vcs_post_update,
    vcs_pre_push,
    vcs_pre_update,
)
from weblate.trans.util import (
    PRIORITY_CHOICES,
    cleanup_path,
    cleanup_repo_url,
    count_words,
    is_plural,
    is_repo_link,
    path_separator,
    sanitize_backend_error_message,
)
from weblate.trans.validators import (
    is_supported_variant_regex,
    validate_autoaccept,
    validate_check_flags,
    validate_enforced_checks,
    validate_file_format_parameters,
    validate_filemask,
    validate_language_code,
    validate_variant_regex,
    validate_vcs_parameters,
)
from weblate.utils import messages
from weblate.utils.celery import (
    delete_task_metadata,
    get_task_progress,
    store_task_metadata,
)
from weblate.utils.change_origin import (
    acting_user_context,
    capture_change_origin,
    get_acting_user,
    get_change_origin,
)
from weblate.utils.colors import ColorChoices
from weblate.utils.decorators import disable_for_loaddata
from weblate.utils.errors import log_handled_exception, report_error
from weblate.utils.fields import EmailField
from weblate.utils.files import PathMatchBudget, PathMatchLimitError, bounded_glob
from weblate.utils.html import format_html_join_comma, list_to_tuples
from weblate.utils.licenses import (
    get_license_choices,
    get_license_name,
    get_license_url,
    is_libre,
)
from weblate.utils.lock import (
    AdvisoryLock,
    LockScope,
    WeblateLock,
    WeblateLockTimeoutError,
)
from weblate.utils.random import get_random_identifier
from weblate.utils.regex import (
    DEFAULT_LANGUAGE_REGEX,
    RegexCompileLimitError,
    compile_generated_regex,
    compile_regex,
    regex_match,
)
from weblate.utils.render import (
    render_repository_template,
    render_template,
    validate_render_addon,
    validate_render_commit,
    validate_render_component,
    validate_repoweb,
)
from weblate.utils.search_budget import (
    SearchBudgetExceededError,
    regex_query_budget_session,
)
from weblate.utils.site import get_site_url
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.stats import ComponentStats
from weblate.utils.task_log import get_visible_task_log
from weblate.utils.tracing import start_span
from weblate.utils.validators import (
    validate_filename,
    validate_re_nonempty,
    validate_repo_url,
    validate_slug,
)
from weblate.vcs.base import (
    LocalRepositoryInitializationConflictError,
    RepositoryAlertDetails,
    RepositoryDiagnosis,
    RepositoryError,
    RepositoryInternalError,
    RepositoryRecoveryEvent,
    RepositoryRedirectError,
    RepositoryRestrictedPathError,
    RepositoryStructuredError,
    RepositorySymlinkError,
    RepositoryTemplateError,
    RepositoryWorktreeError,
    get_repository_error_diagnoses,
    is_possible_checkout_error,
    is_ssh_host_key_mismatch_error,
    is_ssh_host_key_verification_error,
    is_valid_revision_hash,
    should_auto_add_ssh_host_key,
)
from weblate.vcs.git import (
    GitMergeRequestBase,
    GitRepository,
    GitWithGerritRepository,
    LocalRepository,
)
from weblate.vcs.models import VCS_REGISTRY
from weblate.vcs.params import VCS_PARAMS, CreateMergeRequest
from weblate.vcs.ssh import add_host_key, has_host_key, resolve_ssh_connection
from weblate.vcs.validation import repository_validation_deadline

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable
    from datetime import datetime
    from typing import BinaryIO
    from uuid import UUID

    from django_stubs_ext import StrOrPromise

    from weblate.addons.models import Addon, AddonCache
    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.checks.base import BaseCheck
    from weblate.formats.base import TranslationFormat
    from weblate.lang.models import LanguageQuerySet, Plural
    from weblate.trans.models import Project
    from weblate.trans.models.unit import UnitAttributesDict
    from weblate.trans.removal import RemovalBatch
    from weblate.utils.change_origin import ChangeOrigin
    from weblate.vcs.base import CommitInfo, Repository, RepositoryLock

MERGE_CHOICES = (
    ("merge", gettext_lazy("Merge")),
    ("rebase", gettext_lazy("Rebase")),
    ("merge_noff", gettext_lazy("Merge without fast-forward")),
)

LOCKING_ALERTS = {
    "MergeFailure",
    "UpdateFailure",
    "PushFailure",
    "ParseError",
    "RepositoryOperationFailure",
}


def iter_variant_keys(
    process_units: models.QuerySet[Unit, Unit], pattern: str, deadline: float
) -> Generator[tuple[int, str, bool]]:
    """Derive matching variant keys in bounded PostgreSQL result batches."""
    key_expression = Func(
        F("context"),
        Value(pattern),
        Value(""),
        Value("g"),
        function="REGEXP_REPLACE",
        output_field=models.TextField(),
    )
    last_pk = None
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError
        batch = process_units.filter(context__regex=pattern)
        if last_pk is not None:
            batch = batch.filter(pk__gt=last_pk)
        matches = list(
            batch.annotate(variant_key=key_expression)
            .annotate(
                key_matches=Case(
                    When(variant_key__regex=pattern, then=Value(True)),
                    default=Value(False),
                )
            )
            .order_by("pk")
            .values_list("pk", "variant_key", "key_matches")[:1000]
        )
        if not matches:
            return
        yield from matches
        last_pk = matches[-1][0]


BITBUCKET_GIT_REPOS_REGEXP = [
    r"(?:ssh|https):\/\/(?:(?:git@|)bitbucket.org)\/([^/]*)\/([^/]*)",
    r"git@bitbucket.org:([^/]*)\/([^/]*)",
]

GITHUB_REPOS_REGEXP = [
    r"(?:git|https):\/\/(?:github.com)\/([^/]*)\/([^/]*)",
    r"git@github.com:([^/]*)\/([^/]*)",
]

PAGURE_REPOS_REGEXP = [r"(?:ssh|https):\/\/(?:(?:git@|)pagure.io)\/([^/]*)\/([^/]*)"]

AZURE_REPOS_REGEXP = [
    r"(?:https):\/\/(?:dev.azure.com)\/([^/]*)\/([^/]*)\/(?:_git)\/([^/]*)",
    r"(?:https):\/\/(?:[^/]*@)?([^/@:]+)\.visualstudio\.com\/([^/]*)\/(?:_git)\/([^/]*)",
    r"(?:[^/]*)\@vs-ssh.visualstudio.com:v3\/([^/]*)\/([^/]*)\/([^/]*)",
    r"(?:git@ssh.dev.azure.com:v3)\/([^/]*)\/([^/]*)\/([^/]*)",
]

REPOWEB_BRANCH = "{{branch}}"
REPOWEB_FILENAME = "{{filename}}"
REPOWEB_LINE = "{{line}}"
BACKGROUND_TASK_TTL = 6 * 3600


def perform_on_link(func):
    """Perform operation on repository link."""

    def on_link_wrapper(self, *args, **kwargs):
        linked = self.linked_component
        if linked:
            # Avoid loading project next time if matches
            if linked.project_id == self.project_id:
                linked.project = self.project
            # Call same method on linked component
            return getattr(linked, func.__name__)(*args, **kwargs)
        return func(self, *args, **kwargs)

    return on_link_wrapper


@dataclass
class LocalHeadChange:
    component: Component
    previous_head: str | None = None
    new_head: str | None = None

    @property
    def changed(self) -> bool:
        return self.new_head is not None and self.new_head != self.previous_head

    @property
    def needs_local_revision_sync(self) -> bool:
        return self.changed or (
            self.new_head is not None and self.component.local_revision != self.new_head
        )

    def refresh_new_head(self) -> str:
        self.new_head = self.component.get_local_head_revision()
        return self.new_head


class CommitTaskPayload(TypedDict):
    reason: str
    user_id: int | None
    force_scan: bool
    previous_head: str | None
    origin: NotRequired[ChangeOrigin]
    acting_user_id: int | None


def prefetch_tasks(components):
    """Prefetch update tasks."""
    component_list = list(components)
    keys = {
        key
        for component in component_list
        for key in (component.update_key, component.repository_operation_update_key)
    }
    task_ids = cache.get_many(keys)
    results: dict[str, AsyncResult] = {
        task_id: AsyncResult(task_id) for task_id in task_ids.values() if task_id
    }
    for component in component_list:
        task_id = component.select_background_task_id(task_ids)
        component.__dict__["background_task"] = results.get(task_id)
    return components


def translation_prefetch_tasks(translations):
    prefetch_tasks([translation.component for translation in translations])
    return translations


def prefetch_glossary_terms(components) -> None:
    if not components:
        return
    lookup = {}
    for component in components:
        lookup[component.glossary_sources_key] = (component, "glossary_sources")
        lookup[f"{component.glossary_sources_key}-index"] = (
            component,
            "glossary_source_index",
        )
    for item, value in cache.get_many(lookup.keys()).items():
        component, attribute = lookup[item]
        component.__dict__[attribute] = value


class FileMaskTimeoutError(TimeoutError):
    """A component file mask took too long to match a path."""


def component_settings_lookups(*, defer: bool) -> list[str | models.Prefetch]:
    """Return the prefetch lookups needed to resolve inherited settings."""
    categories = [
        "__".join(["category"] * depth) for depth in range(1, CATEGORY_DEPTH + 1)
    ]
    lookups: list[str | models.Prefetch]
    if defer:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Category, Project

        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import Workspace

        lookups = [models.Prefetch("project", queryset=Project.objects.defer_huge())]
        for category in categories:
            lookups.extend(
                (
                    models.Prefetch(category, queryset=Category.objects.defer_huge()),
                    models.Prefetch(
                        f"{category}__project", queryset=Project.objects.defer_huge()
                    ),
                )
            )
        lookups.append(
            models.Prefetch(
                "project__workspace",
                queryset=Workspace.objects.defer_huge().with_display_names(),
            )
        )
    else:
        lookups = ["project__workspace"]
    lookups.extend(f"{category}__project__workspace" for category in categories)
    return lookups


class ComponentQuerySet(models.QuerySet["Component", "Component"]):
    # pylint: disable-next=arguments-differ
    def select_for_update(self) -> ComponentQuerySet:  # type: ignore[override]
        # Use weaker locking and limit locking to the Component table only.
        return super().select_for_update(no_key=True, of=("self",))

    def get_for_update(self, *args, **kwargs) -> Component:
        return self.select_for_update().get(*args, **kwargs)

    def prefetch(self, alerts: bool = True, defer: bool = True):
        result = self
        linked_component: str | models.Prefetch
        linked_component_project: str | models.Prefetch
        linked_component_project_workspace: str | models.Prefetch
        if defer:
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.models import Project

            # ruff: ignore[import-outside-top-level]
            from weblate.workspaces.models import Workspace

            result = result.defer_huge()
            linked_component = models.Prefetch(
                "linked_component", queryset=Component.objects.defer_huge()
            )
            linked_component_project = models.Prefetch(
                "linked_component__project", queryset=Project.objects.defer_huge()
            )
            linked_component_project_workspace = models.Prefetch(
                "linked_component__project__workspace",
                queryset=Workspace.objects.defer_huge(),
            )
        else:
            linked_component = "linked_component"
            linked_component_project = "linked_component__project"
            linked_component_project_workspace = "linked_component__project__workspace"
        if alerts:
            result = result.prefetch_related(
                models.Prefetch("alert_set", queryset=Alert.objects.order_component())
            )

        return result.prefetch_related(
            *component_settings_lookups(defer=defer),
            linked_component,
            linked_component_project,
            linked_component_project_workspace,
        )

    def defer_huge(self):
        return self.defer(*HUGE_INHERITABLE_SETTINGS)

    def filter_by_path(
        self, path: str, *, exact_depth: bool = False
    ) -> ComponentQuerySet:
        try:
            project, *categories, component = path.split("/")
        except ValueError as error:
            raise Component.DoesNotExist from error
        if len(categories) > CATEGORY_DEPTH:
            return self.none()
        kwargs: dict[str, str | None] = {}
        prefix = ""
        for category in reversed(categories):
            kwargs[f"{prefix}category__slug"] = category
            prefix = f"category__{prefix}"
        if exact_depth or not kwargs:
            kwargs[f"{prefix}category"] = None
        return self.filter(
            slug__iexact=component, project__slug__iexact=project, **kwargs
        )

    def get_by_path(self, path: str) -> Component:
        return self.filter_by_path(path, exact_depth=True).get()

    def get_linked(self, val):
        """Return component for linked repo."""
        if not is_repo_link(val):
            return None
        return self.get_by_path(val[10:])

    def order_project(self):
        """Ordering in global scope by project name."""
        return self.order_by("project__name", "name")

    def order(self):
        """Ordering in project scope by priority."""
        return self.order_by("priority", "is_glossary", "name")

    def with_repo(self):
        return self.exclude(repo__startswith="weblate:")

    def filter_access(self, user: User):
        """Filter components by visibility, not by an action permission."""
        result = self
        if user.needs_project_filter:
            result = result.filter(user.get_project_access_query("project"))
        if user.needs_component_restrictions_filter:
            result = result.filter(user.get_component_access_query())
        return result

    def filter_permission_scope(self, user: User, permission: str):
        """Filter components by a role permission scope."""
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.scope import get_permission_scope_query

        return self.filter(
            get_permission_scope_query(
                user,
                permission,
                component_path="",
            )
        )

    def search(self, query: str):
        return self.filter(
            Q(name__icontains=query) | Q(slug__icontains=query)
        ).select_related(
            "project",
            "category__project",
            "category__category",
            "category__category__project",
            "category__category__category",
            "category__category__category__project",
        )


class ComponentLink(models.Model):
    component = models.ForeignKey(
        "trans.Component",
        on_delete=models.CASCADE,
    )
    project = models.ForeignKey(
        "trans.Project",
        on_delete=models.CASCADE,
    )
    category = models.ForeignKey(
        "trans.Category",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        db_table = "trans_component_links"
        unique_together = (("component", "project"),)

    def __str__(self) -> str:
        if self.category:
            return f"{self.component} -> {self.category}"
        return f"{self.component} -> {self.project}"


class OldComponentSettings(TypedDict):
    check_flags: str
    project_id: int | None
    category_id: int | None
    source_language_id: int | None
    vcs: str
    push: str
    push_branch: str
    branch: str
    repo: str


OldComponentSetting = TypeVar("OldComponentSetting")


class Component(  # ruff: ignore[too-many-public-methods]
    models.Model, PathMixin, CacheKeyMixin, ComponentCategoryMixin, LockMixin
):
    repository_redirect_changes: list[tuple[str, str, str]] | None = None

    AUDIT_SETTINGS: ClassVar[tuple[str, ...]] = (
        "restricted",
        "enable_suggestions",
        "suggestion_voting",
        "suggestion_autoaccept",
        "new_lang",
        "manage_units",
        "glossary_term_review",
        "allow_translation_propagation",
        "contribute_project_tm",
        "check_flags",
        "enforced_checks",
    )
    LINKED_REPOSITORY_SETTINGS: ClassVar[tuple[str, ...]] = (
        "vcs_params",
        "push_on_commit",
        "push_on_update",
        "commit_pending_age",
        "auto_lock_error",
    )
    LINKED_REPOSITORY_SETTING_MESSAGE = gettext_lazy(
        "Option is not available for linked repositories. Setting from linked component will be used."
    )
    INTEGRATION_LOCKED_FIELD_MESSAGE = gettext_lazy(
        "This field is managed by the repository integration and can not be changed."
    )

    name = models.CharField(
        verbose_name=gettext_lazy("Component name"),
        max_length=COMPONENT_NAME_LENGTH,
        help_text=gettext_lazy("Display name"),
    )
    slug = models.SlugField(
        verbose_name=gettext_lazy("URL slug"),
        max_length=COMPONENT_NAME_LENGTH,
        help_text=gettext_lazy("Name used in URLs and filenames."),
        validators=[validate_slug],
    )
    project = models.ForeignKey(
        "trans.Project",
        verbose_name=gettext_lazy("Project"),
        on_delete=models.deletion.CASCADE,
        db_index=False,
    )
    category = models.ForeignKey(
        "trans.Category",
        verbose_name=gettext_lazy("Category"),
        on_delete=models.deletion.CASCADE,
        null=True,
        blank=True,
    )
    vcs = models.CharField(
        verbose_name=gettext_lazy("Version control system"),
        max_length=20,
        help_text=gettext_lazy(
            "Version control system to use to access your "
            "repository containing translations. You can also choose "
            "additional integration with third party providers to "
            "submit pull/merge requests."
        ),
        choices=VCS_REGISTRY.get_choices(),
        default=settings.DEFAULT_VCS,
    )
    vcs_params = models.JSONField(
        verbose_name=gettext_lazy("Version control parameters"),
        default=dict,
        blank=True,
        validators=[validate_vcs_parameters],
    )
    repo = models.CharField(
        verbose_name=gettext_lazy("Source code repository"),
        max_length=REPO_LENGTH,
        help_text=gettext_lazy(
            "URL of a repository, use weblate://project/component "
            "to share it with other component."
        ),
        validators=[validate_repo_url],
    )
    linked_component = models.ForeignKey(
        "trans.Component",
        verbose_name=gettext_lazy("Project"),
        on_delete=models.deletion.CASCADE,
        null=True,
        editable=False,
    )
    push = models.CharField(
        verbose_name=gettext_lazy("Repository push URL"),
        max_length=REPO_LENGTH,
        help_text=gettext_lazy(
            "URL of a push repository, pushing is turned off if empty. When using pull/merge requests, keep empty to fork the repository."
        ),
        blank=True,
        validators=[validate_repo_url],
    )
    repoweb = models.CharField(
        verbose_name=gettext_lazy("Repository browser"),
        max_length=200,
        help_text=gettext_lazy(
            "Link to repository browser, use {{branch}} for branch, "
            "{{filename}} and {{line}} as filename and line placeholders. "
            "You might want to strip leading directory by using {{filename|parentdir}}."
        ),
        validators=[validate_repoweb],
        blank=True,
    )
    repoweb_translations = models.CharField(
        verbose_name=gettext_lazy("Repository browser for translations"),
        max_length=200,
        help_text=gettext_lazy(
            "Link to repository browser for translation files, use {{branch}} for "
            "branch, {{filename}} and {{line}} as filename and line placeholders. "
            "If left empty, the Repository browser above will be used. "
            "You might want to strip leading directory by using {{filename|parentdir}}."
        ),
        validators=[validate_repoweb],
        blank=True,
    )
    git_export = models.CharField(
        verbose_name=gettext_lazy("Exported repository URL"),
        max_length=60 + PROJECT_NAME_LENGTH + COMPONENT_NAME_LENGTH,
        help_text=gettext_lazy(
            "URL of repository where users can fetch changes from Weblate"
        ),
        blank=True,
    )
    report_source_bugs = EmailField(
        verbose_name=gettext_lazy("Source string bug reporting address"),
        help_text=gettext_lazy(
            "E-mail address for reports on errors in source strings. "
            "Leave empty for no e-mails."
        ),
        blank=True,
    )
    branch = models.CharField(
        verbose_name=gettext_lazy("Repository branch"),
        max_length=BRANCH_LENGTH,
        help_text=gettext_lazy("Repository branch to translate"),
        default="",
        blank=True,
    )
    push_branch = models.CharField(
        verbose_name=gettext_lazy("Push branch"),
        max_length=BRANCH_LENGTH,
        help_text=gettext_lazy(
            "Branch for pushing changes. Leave empty to use repository branch when "
            "pushing directly to the repository. When using pull/merge requests, "
            "specify a branch name different from the repository branch."
        ),
        default="",
        blank=True,
    )
    filemask = models.CharField(
        verbose_name=gettext_lazy("File mask"),
        max_length=FILENAME_LENGTH,
        validators=[validate_filemask, validate_filename],
        help_text=gettext_lazy(
            "Path of files to translate relative to repository root,"
            " use * instead of language code, "
            "for example: po/*.po or locale/*/LC_MESSAGES/django.po."
        ),
    )
    screenshot_filemask = models.CharField(
        verbose_name=gettext_lazy("Screenshot file mask"),
        max_length=FILENAME_LENGTH,
        blank=True,
        validators=[validate_filemask, validate_filename],
        help_text=gettext_lazy(
            "Path of screenshots relative to repository root, "
            "for example: docs/screenshots/*.png."
        ),
    )
    template = models.CharField(
        verbose_name=gettext_lazy("Monolingual base language file"),
        max_length=FILENAME_LENGTH,
        blank=True,
        help_text=gettext_lazy(
            "Filename of translation base file, containing all strings "
            "and their source "
            "for monolingual translations."
        ),
        validators=[validate_filename],
    )
    edit_template = models.BooleanField(
        verbose_name=gettext_lazy("Edit base file"),
        default=True,
        help_text=gettext_lazy(
            "Whether users will be able to edit the base file "
            "for monolingual translations."
        ),
    )
    intermediate = models.CharField(
        verbose_name=gettext_lazy("Intermediate language file"),
        max_length=FILENAME_LENGTH,
        blank=True,
        help_text=gettext_lazy(
            "Filename of intermediate translation file. In most cases "
            "this is a translation file provided by developers and is "
            "used when creating actual source strings."
        ),
        validators=[validate_filename],
    )

    new_base = models.CharField(
        verbose_name=gettext_lazy("Template for new translations"),
        max_length=FILENAME_LENGTH,
        blank=True,
        help_text=gettext_lazy(
            "Filename of file used for creating new translations. "
            "For gettext choose .pot file."
        ),
        validators=[validate_filename],
    )
    file_format = models.CharField(
        verbose_name=gettext_lazy("File format"),
        max_length=50,
        choices=FILE_FORMATS.get_choices(),
        blank=False,
    )

    file_format_params = models.JSONField(
        verbose_name=gettext_lazy("File format parameters"),
        default=dict,
        blank=True,
        validators=[validate_file_format_parameters],
    )

    locked = models.BooleanField(
        verbose_name=gettext_lazy("Locked"),
        default=False,
        help_text=gettext_lazy(
            "Locked component will not get any translation updates."
        ),
    )
    hide_glossary_matches = models.BooleanField(
        verbose_name=gettext_lazy("Do not show glossary matches"),
        default=False,
        help_text=gettext_lazy("Hides the glossary panel in the translation editor."),
    )
    allow_translation_propagation = models.BooleanField(
        verbose_name=gettext_lazy("Allow translation propagation"),
        default=settings.DEFAULT_TRANSLATION_PROPAGATION,
        help_text=gettext_lazy(
            "Whether translation updates in other components "
            "will cause automatic translation in this one"
        ),
    )
    contribute_project_tm = models.BooleanField(
        verbose_name=gettext_lazy("Contribute to project translation memory"),
        default=True,
        help_text=gettext_lazy(
            "Allow this component's translations to be added to the project-level"
            " translation memory."
        ),
    )
    # This should match definition in WorkflowSetting
    enable_suggestions = models.BooleanField(
        verbose_name=gettext_lazy("Turn on suggestions"),
        default=True,
        help_text=gettext_lazy("Whether to allow translation suggestions at all."),
    )
    # This should match definition in WorkflowSetting
    suggestion_voting = models.BooleanField(
        verbose_name=gettext_lazy("Suggestion voting"),
        default=False,
        help_text=gettext_lazy("Allows users to vote on suggestions."),
    )
    # This should match definition in WorkflowSetting
    suggestion_autoaccept = models.PositiveSmallIntegerField(
        verbose_name=gettext_lazy("Automatically accept suggestions"),
        default=0,
        help_text=gettext_lazy(
            "Automatically accept suggestions with this number of votes,"
            " use 0 to turn it off."
        ),
        validators=[validate_autoaccept],
    )
    check_flags = models.TextField(
        verbose_name=gettext_lazy("Translation flags"),
        default="",
        help_text=gettext_lazy(
            "Additional comma-separated flags to influence Weblate behavior."
        ),
        validators=[validate_check_flags],
        blank=True,
    )
    enforced_checks = models.JSONField(
        verbose_name=gettext_lazy("Enforced checks"),
        help_text=gettext_lazy("List of checks which can not be dismissed."),
        default=list,
        blank=True,
    )
    inherit_enforced_checks = models.BooleanField(
        default=True,
        verbose_name=gettext_lazy("Inherit enforced checks"),
        help_text=gettext_lazy(
            "Use enforced checks from the project, category or workspace."
        ),
    )

    # Licensing
    license = models.CharField(
        verbose_name=gettext_lazy("Translation license"),
        max_length=150,
        blank=not settings.LICENSE_REQUIRED,
        default="",
        choices=get_license_choices(),
    )
    inherit_license = models.BooleanField(
        verbose_name=gettext_lazy("Inherit translation license"),
        default=True,
        help_text=gettext_lazy(
            "Use the translation license configured in the category or project."
        ),
    )
    agreement = models.TextField(
        verbose_name=gettext_lazy("Contributor license agreement"),
        blank=True,
        default="",
        help_text=gettext_lazy(
            "Contributor license agreement which needs to be approved before a user can "
            "translate this component."
        ),
    )
    inherit_agreement = models.BooleanField(
        verbose_name=gettext_lazy("Inherit contributor license agreement"),
        default=True,
        help_text=gettext_lazy(
            "Use the contributor license agreement configured in the category or project."
        ),
    )

    # Adding new language
    new_lang = models.CharField(
        verbose_name=gettext_lazy("Adding new translation"),
        max_length=10,
        choices=NEW_LANG_CHOICES,
        default="add",
        help_text=gettext_lazy("How to handle requests for creating new translations."),
    )
    inherit_new_lang = models.BooleanField(
        verbose_name=gettext_lazy("Inherit adding new translations"),
        default=True,
        help_text=gettext_lazy(
            "Use the adding new translations setting configured in the category or project."
        ),
    )
    language_code_style = models.CharField(
        verbose_name=gettext_lazy("Language code style"),
        max_length=20,
        choices=LANGUAGE_CODE_STYLE_CHOICES,
        default="",
        blank=True,
        help_text=gettext_lazy(
            "Customize language code used to generate the filename for "
            "translations created by Weblate."
        ),
    )
    inherit_language_code_style = models.BooleanField(
        verbose_name=gettext_lazy("Inherit language code style"),
        default=True,
        help_text=gettext_lazy(
            "Use the language code style configured in the category or project."
        ),
    )
    manage_units = models.BooleanField(
        verbose_name=gettext_lazy("Manage strings"),
        default=False,
        help_text=gettext_lazy(
            "Enables adding, removing, and editing source strings and keys in Weblate. If your "
            "strings are extracted from the source code or managed externally you "
            "probably want to keep it disabled."
        ),
    )

    # VCS config
    merge_style = models.CharField(
        verbose_name=gettext_lazy("Merge style"),
        max_length=10,
        choices=MERGE_CHOICES,
        default=settings.DEFAULT_MERGE_STYLE,
        help_text=gettext_lazy(
            "Define whether Weblate should merge the upstream repository "
            "or rebase changes onto it."
        ),
    )
    commit_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when translating"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_commit],
        default=settings.DEFAULT_COMMIT_MESSAGE,
    )
    inherit_commit_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when translating"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when translating configured in the category or project."
        ),
    )
    add_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when adding translation"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_commit],
        default=settings.DEFAULT_ADD_MESSAGE,
    )
    inherit_add_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when adding translation"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when adding translation configured in the category or project."
        ),
    )
    delete_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when removing translation"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_commit],
        default=settings.DEFAULT_DELETE_MESSAGE,
    )
    inherit_delete_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when removing translation"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when removing translation configured in the category or project."
        ),
    )
    merge_message = models.TextField(
        # Translators: The commit message, for when merging the translation
        verbose_name=gettext_lazy("Commit message when merging translation"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_component],
        default=settings.DEFAULT_MERGE_MESSAGE,
    )
    inherit_merge_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when merging translation"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when merging translation configured in the category or project."
        ),
    )
    addon_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when add-on makes a change"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_addon],
        default=settings.DEFAULT_ADDON_MESSAGE,
    )
    inherit_addon_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when add-on makes a change"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when add-on makes a change configured in the category or project."
        ),
    )
    pull_message = models.TextField(
        verbose_name=gettext_lazy("Merge request message"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_addon],
        default=settings.DEFAULT_PULL_MESSAGE,
    )
    inherit_pull_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit merge request message"),
        default=True,
        help_text=gettext_lazy(
            "Use the merge request message configured in the category or project."
        ),
    )
    push_on_commit = models.BooleanField(
        verbose_name=gettext_lazy("Push on commit"),
        default=settings.DEFAULT_PUSH_ON_COMMIT,
        help_text=gettext_lazy(
            "Whether the repository should be pushed upstream on every commit."
        ),
    )
    push_on_update = models.BooleanField(
        verbose_name=gettext_lazy("Push on update"),
        default=True,
        help_text=gettext_lazy(
            "Whether the repository should be pushed upstream after updating it, "
            "even when the update did not commit any translations. When turned "
            "off, commits made by the update are pushed with the next translation "
            "commit."
        ),
    )
    commit_pending_age = models.SmallIntegerField(
        verbose_name=gettext_lazy("Age of changes to commit"),
        default=settings.COMMIT_PENDING_HOURS,
        validators=[MaxValueValidator(2160)],
        help_text=gettext_lazy(
            "Time in hours after which any pending changes will be "
            "committed to the VCS."
        ),
    )
    auto_lock_error = models.BooleanField(
        verbose_name=gettext_lazy("Lock on error"),
        default=settings.DEFAULT_AUTO_LOCK_ERROR,
        help_text=gettext_lazy(
            "Whether the component should be locked on repository errors."
        ),
    )

    source_language = models.ForeignKey(
        Language,
        verbose_name=gettext_lazy("Source language"),
        help_text=gettext_lazy("Language used for source strings in all components"),
        default=get_default_lang,
        on_delete=models.deletion.PROTECT,
    )
    language_regex = RegexField(
        verbose_name=gettext_lazy("Language filter"),
        validators=[validate_re_nonempty],
        max_length=500,
        default=DEFAULT_LANGUAGE_REGEX,
        help_text=gettext_lazy(
            "Regular expression used to filter "
            "translation files when scanning for file mask."
        ),
    )
    variant_regex = RegexField(
        verbose_name=gettext_lazy("Variants regular expression"),
        validators=[validate_re_nonempty],
        max_length=190,
        default="",
        blank=True,
        help_text=gettext_lazy(
            "Regular expression used to determine variants of a string."
        ),
    )

    priority = models.IntegerField(
        default=100,
        choices=PRIORITY_CHOICES,
        verbose_name=gettext_lazy("Priority"),
        help_text=gettext_lazy(
            "Components with higher priority are offered first to translators."
        ),
    )
    restricted = models.BooleanField(
        verbose_name=gettext_lazy("Restricted component"),
        default=settings.DEFAULT_RESTRICTED_COMPONENT,
        db_index=True,
        help_text=gettext_lazy(
            "Restrict access to the component to only "
            "those explicitly given permission."
        ),
    )

    links = models.ManyToManyField(
        "trans.Project",
        verbose_name=gettext_lazy("Share in projects"),
        blank=True,
        related_name="shared_components",
        through="ComponentLink",
        help_text=gettext_lazy(
            "Choose additional projects where this component will be listed."
        ),
    )

    # Glossary management
    is_glossary = models.BooleanField(
        verbose_name=gettext_lazy("Use as a glossary"),
        default=False,
        db_index=True,
        help_text=gettext_lazy(
            "Glossaries are different from regular translations but help keep track of and share consistent terminology."
        ),
    )
    glossary_term_review = models.BooleanField(
        verbose_name=gettext_lazy("Review new source terms"),
        default=False,
        help_text=gettext_lazy(
            "Require review of new source terms proposed by glossary contributors."
        ),
    )
    glossary_color = models.CharField(
        verbose_name=gettext_lazy("Glossary color"),
        max_length=30,
        choices=ColorChoices.choices,
        blank=False,
        default=ColorChoices.SILVER,
    )
    remote_revision = models.CharField(max_length=200, default="", blank=True)
    local_revision = models.CharField(max_length=200, default="", blank=True)
    processed_revision = models.CharField(max_length=200, default="", blank=True)
    pull_request_url = models.URLField(
        max_length=2048, default="", blank=True, editable=False
    )

    key_filter = RegexField(
        verbose_name=gettext_lazy("Key filter"),
        max_length=500,
        default="",
        help_text=gettext_lazy(
            "Regular expression used to filter keys. This is only available for monolingual formats."
        ),
        blank=True,
    )

    secondary_language = models.ForeignKey(
        Language,
        verbose_name=gettext_lazy("Secondary language"),
        help_text=format_lazy(
            "{} {}",
            gettext_lazy(
                "Additional language to show together with the source language while translating."
            ),
            gettext_lazy("This setting is inherited from the project if left empty."),
        ),
        default=None,
        blank=True,
        null=True,
        related_name="component_secondary_languages",
        on_delete=models.deletion.PROTECT,
    )
    inherit_secondary_language = models.BooleanField(
        verbose_name=gettext_lazy("Inherit secondary language"),
        default=True,
        help_text=gettext_lazy(
            "Use the secondary language configured in the category or project."
        ),
    )

    objects = ComponentQuerySet.as_manager()

    is_lockable = True
    remove_permission = "component.edit"
    settings_permission = "component.edit"

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        verbose_name = "Component"
        verbose_name_plural = "Components"
        indexes = [  # ruff: ignore[mutable-class-default]
            models.Index(fields=["project", "allow_translation_propagation"]),
            models.Index(fields=["repo", "branch"], name="trans_comp_repo_branch_idx"),
        ]
        constraints = [  # ruff: ignore[mutable-class-default]
            models.UniqueConstraint(
                "project",
                "category",
                Upper("slug"),
                name="component_slug_ci_unique",
                nulls_distinct=False,
            ),
            models.UniqueConstraint(
                name="component_name_unique",
                fields=["project", "category", "name"],
                nulls_distinct=False,
            ),
        ]

    def __str__(self) -> str:
        return f"{self.category or self.project}/{self.name}"

    def __init__(self, *args, **kwargs) -> None:
        if not args:
            apply_create_inheritance_defaults(kwargs, set(kwargs))
        super().__init__(*args, **kwargs)
        self._file_format = None
        self.stats = ComponentStats(self)
        self.needs_cleanup = False
        self.alerts_trigger: dict[str, list[dict]] = {}
        self.updated_sources: set[int] = set()
        self.old_component_settings = self.get_old_component_settings()
        self._sources: dict[int, Unit] = {}
        self._sources_prefetched = False
        self.logs: list[str] = []
        self.translations_count: int | None = None
        self.translations_progress = 0
        self.removal_batch: RemovalBatch | None = None
        self.batch_checks = False
        self.refresh_peer_source_checks = False
        self.batched_checks: set[str] = set()
        self.batch_memory = False
        self.batched_memory: list[MemoryUpdatePayload] = []
        self.needs_variants_update = False
        self._invalidate_scheduled = False
        self._alerts_scheduled = False
        self._template_check_done = False
        self._glossary_sync_scheduled = False
        self.new_lang_error_message: str | None = None

    def save(self, *args, **kwargs) -> None:
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with self._creation_path_lock(using):
            self._save_with_link_lock(*args, **kwargs)

    @contextmanager
    def _creation_path_lock(self, using: str) -> Generator[None]:
        """Serialize checkout creation with categories sharing the namespace."""
        if self.pk or not self.project_id:
            yield
            return
        from weblate.trans.models.category import Category  # ruff: ignore[import-outside-top-level]

        with transaction.atomic(using=using):
            Category.category_tree_lock(
                self.project_id, using=using
            ).acquire_transaction()
            # Validation can create the checkout before the component is
            # persisted. Check ownership on both sides of that gap.
            self.validate_creation_parent(using)
            self.clean_unique_together()
            yield

    def _save_with_link_lock(self, *args, **kwargs) -> None:
        update_fields = kwargs.get("update_fields")
        if self.is_repo_link and (update_fields is None or "repo" in update_fields):
            using = kwargs.get("using") or router.db_for_write(
                type(self), instance=self
            )
            with transaction.atomic(using=using):
                # Every new repository link must see links committed by earlier
                # writers before it decides whether this target has children.
                AdvisoryLock(
                    (LockScope.REPOSITORY_LINK, 1),
                    scope="repository-link",
                    using=using,
                ).acquire_transaction()
                self.clean_repo_link()
                self._save_locked(*args, **kwargs)
            return
        self._save_locked(*args, **kwargs)

    def _save_locked(self, *args, **kwargs) -> None:
        previous_project = self.old_component_settings.get("project_id")
        previous_source = self.old_component_settings.get("source_language_id")
        update_fields = kwargs.get("update_fields")
        if (
            self.pk
            and previous_project is not None
            and previous_project != self.project_id
            and (
                update_fields is None or {"project", "project_id"} & set(update_fields)
            )
        ):
            from weblate.auth.models import validate_component_project_move  # ruff: ignore[import-outside-top-level]

            validate_component_project_move((self.pk,))
        source_changed = (
            previous_source is not None
            and previous_source != self.source_language_id
            and (
                update_fields is None
                or {"source_language", "source_language_id"}.intersection(update_fields)
            )
        )
        if (
            self.pk
            and previous_project is not None
            and (previous_project != self.project_id or source_changed)
        ):
            repository = self.repository
            if previous_project != self.project_id:
                # The pending journal describes the persisted checkout.
                repository = Component.objects.get(pk=self.pk).build_repository(
                    lock_override=repository.lock
                )
            with (
                repository.lock,
                source_project_gate(
                    [previous_project, self.project_id],
                    using=self._state.db or "default",
                    exclusive=True,
                ),
            ):
                self._save(*args, **kwargs)
                if source_changed:
                    from weblate.trans.models.source import reconcile_component_parents  # ruff: ignore[import-outside-top-level]

                    reconcile_component_parents(self)
        else:
            self._save(*args, **kwargs)

    def _save(self, *args, **kwargs) -> None:
        with ExitStack() as stack:
            self._save_component(stack, *args, **kwargs)

    def prepare_component_storage_move(self, old: Component, stack: ExitStack) -> None:
        self.prepare_storage_move(old, stack, (old,))
        # Recovery or form validation may have reconciled the revision
        # through a different instance while this instance was being edited.
        self.local_revision = Component.objects.values_list(
            "local_revision", flat=True
        ).get(pk=self.pk)

    @contextmanager
    def atomic_path_change(
        self, moved_paths: list[tuple[str, str]], *, using: str | None = None
    ) -> Generator[None]:
        """Restore moved checkouts if the database transaction rolls back."""
        using = using or router.db_for_write(type(self), instance=self)
        committed = False

        def mark_committed() -> None:
            nonlocal committed
            committed = True

        try:
            with transaction.atomic(using=using):
                transaction.on_commit(mark_committed, using=using)
                yield
        except Exception:
            if not committed:
                for old_path, new_path in moved_paths:
                    if not os.path.lexists(old_path) and os.path.exists(new_path):
                        os.rename(new_path, old_path)
                self.invalidate_path_cache()
                self.drop_repository_cache()
            raise

    def _save_component(  # ruff: ignore[complex-structure, too-many-locals, too-many-statements]
        self, stack: ExitStack, *args, defer_after_save: bool = False, **kwargs
    ) -> None:
        """
        Save wrapper.

        It updates the back-end repository and regenerates translation data.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import component_after_save

        seed_source_component_id = getattr(self, "seed_source_component_id", None)
        copy_seed_addons = getattr(self, "copy_seed_addons", False)
        seed_author = getattr(self, "seed_author", None)
        repository_redirect_changes = self.repository_redirect_changes or []
        if repository_redirect_changes and kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = {
                *kwargs["update_fields"],
                *(field for field, _old, _new in repository_redirect_changes),
            }

        self.drop_file_format_cache()
        self.set_default_branch()
        locked_repository = self.__dict__.get("repository")

        # Repository links change both the effective repository object and
        # the delegated filesystem path.
        self.refresh_linked_component()
        update_fields = kwargs.get("update_fields")

        # Detect if VCS config has changed (so that we have to pull the repo)
        changed_git = True
        changed_setup = False
        changed_template = False
        changed_variant = False
        changed_enforced_checks = False
        create = True

        # Sets the key_filter to blank if the file format is bilingual
        if self.key_filter and not self.has_template():
            self.key_filter = ""

        # Newly imported units update translation memory as part of the import
        # loop. A full component TM import is only needed when contribution is
        # enabled later for units that already exist.
        update_tm = False
        restricted_changed = False
        project_changed = False
        location_changed = False
        glossary_settings_changed = False
        old_full_slug = None
        old_source_project_id = None
        old_workspace_id = None
        old = self
        path_changed = False
        moved_paths: list[tuple[str, str]] = []

        if not self.id:
            validate_variant_regex(self.variant_regex)
        if self.id:
            old = Component.objects.get(pk=self.pk)
            changed_variant = old.variant_regex != self.variant_regex
            if changed_variant:
                validate_variant_regex(self.variant_regex)
            if (
                locked_repository is not None
                and locked_repository.lock.lock_object.is_locked
            ):
                # Reuse the lock already held by locked_for_update() when
                # committing pending changes through the freshly loaded old state.
                old.__dict__["repository"] = old.build_repository(
                    lock_override=locked_repository.lock
                )
            old_full_slug = old.full_slug
            old_source_project_id = old.project_id
            old_workspace_id = old.project.workspace_id
            restricted_changed = old.restricted != self.restricted
            glossary_settings_changed = old.is_glossary != self.is_glossary
            changed_git = (
                (old.vcs != self.vcs)
                or (old.repo != self.repo)
                or (old.push != self.push)
                or (old.branch != self.branch)
                or (old.filemask != self.filemask)
                or (old.language_regex != self.language_regex)
            )
            update_fields = self.clear_changed_pull_request_url(old, update_fields)
            kwargs["update_fields"] = update_fields
            changed_template = (old.intermediate != self.intermediate) or (
                old.template != self.template
            )
            changed_setup = (
                (old.file_format != self.file_format)
                or (
                    get_effective_params_for_file_format(
                        old.file_format, old.file_format_params
                    )
                    != get_effective_params_for_file_format(
                        self.file_format, self.file_format_params
                    )
                )
                or (old.edit_template != self.edit_template)
                or (old.new_base != self.new_base)
                or changed_template
                or old.key_filter != self.key_filter
            )
            if changed_setup:
                old.commit_pending("changed setup", None)
                # Committing pending changes can advance HEAD and persists the
                # revision without updating this component instance. Fetch the
                # value directly to preserve the pre-save settings snapshot.
                self.local_revision = Component.objects.values_list(
                    "local_revision", flat=True
                ).get(pk=self.pk)
                if old.key_filter != self.key_filter:
                    self.drop_key_filter_cache()

            update_fields_set = self.disable_inheritance_for_changed_settings(
                old, update_fields
            )
            if update_fields_set is not None:
                kwargs["update_fields"] = update_fields_set
                update_fields = update_fields_set
            restricted_changed = restricted_changed and (
                update_fields is None or "restricted" in update_fields
            )
            project_changed = old.project_id != self.project_id and should_track_field(
                self, "project", update_fields
            )
            location_changed = project_changed or (
                old.category_id != self.category_id
                and should_track_field(self, "category", update_fields)
            )
            glossary_settings_changed = (
                glossary_settings_changed
                and (update_fields is None or "is_glossary" in update_fields)
            ) or (restricted_changed and (old.is_glossary or self.is_glossary))

            path_changed = location_changed or (
                old.slug != self.slug
                and should_track_field(self, "slug", update_fields)
            )
            if path_changed:
                self.prepare_component_storage_move(old, stack)
                using = kwargs.get("using") or router.db_for_write(
                    type(self), instance=self
                )
                stack.enter_context(self.atomic_path_change(moved_paths, using=using))
            if not location_changed:
                self.generate_changes(old, update_fields=update_fields)
            if changed_git and not path_changed:
                self.drop_repository_cache()

            changed_enforced_checks = (
                old.enforced_checks != self.enforced_checks
                or old.inherit_enforced_checks != self.inherit_enforced_checks
                or old.effective_enforced_checks != self.effective_enforced_checks
            )

            create = False

            # Detect if the component had TM contribution disabled but changed to enabled.
            update_tm = self.contribute_project_tm and not old.contribute_project_tm
            if restricted_changed and not self.restricted:
                update_tm = update_tm or self.project.contribute_shared_tm
        elif self.is_glossary:
            # Creating new glossary

            # Turn on unit management for glossary and disable adding languages
            # as they are added automatically
            self.manage_units = True
            self.new_lang = "none"
            self.inherit_new_lang = False
            # Make sure it is listed in project glossaries now
            self.project.all_glossaries.append(self)
            if not self.restricted:
                self.project.glossaries.append(self)

        # Remove leading ./ from paths
        self.filemask = cleanup_path(self.filemask)
        self.screenshot_filemask = cleanup_path(self.screenshot_filemask)
        self.template = cleanup_path(self.template)
        self.intermediate = cleanup_path(self.intermediate)
        self.new_base = cleanup_path(self.new_base)

        cleanup_configs = (
            self.get_conflicting_repository_setup_configs() if self.id else set()
        )
        cleanup_conflicting_repository_setup = (
            self.has_conflicting_repository_setup_changed() if self.id else False
        )

        # Stored cross-component warnings can outlive a restriction or project move.
        boundary_changed = (
            restricted_changed
            or project_changed
            or (
                not create
                and any(
                    (update_fields is None or field in update_fields)
                    and getattr(old, field) != getattr(self, field)
                    for field in ("name", "allow_translation_propagation")
                )
            )
        )
        with transaction.atomic() if boundary_changed else nullcontext():
            if boundary_changed:
                from weblate.checks.locks import (  # ruff: ignore[import-outside-top-level]
                    lock_check_projects,
                )

                lock_check_projects(
                    {
                        project_id
                        for project_id in (self.project_id, old_source_project_id)
                        if project_id is not None
                    },
                    exclusive=True,
                )
            if location_changed:
                # Serialize the move with history writers holding FOR KEY SHARE.
                Component.objects.using(using).select_for_update().values_list(
                    "pk", flat=True
                ).get(pk=self.pk)
            super().save(*args, **kwargs)
            self.clear_changed_repository_backlog(old, update_fields)
            if project_changed:
                history = Change.objects.using(using).filter(component=self)
                history.exclude(project_id=self.project_id).update(
                    project_id=self.project_id
                )
                history.filter(category__isnull=False).exclude(
                    category__project_id=self.project_id
                ).update(category_id=self.category_id)
                self._move_unit_labels(old, using=using)
            if location_changed:
                self.generate_changes(old, update_fields=update_fields)
            if (
                project_changed
                and old_workspace_id is not None
                and old_workspace_id != self.project.workspace_id
                and "weblate.billing" in settings.INSTALLED_APPS
            ):
                from weblate.billing.models import (  # ruff: ignore[import-outside-top-level]
                    Billing,
                    schedule_libre_warning_refresh,
                )

                schedule_libre_warning_refresh(
                    Billing.objects.using(self._state.db).filter(
                        workspace_id=old_workspace_id
                    )
                )
            if path_changed:
                self.check_rename(old, moved_paths=moved_paths)
                self.drop_repository_cache()
                old.component_set.update(repo=self.get_repo_link_url())
            if boundary_changed:
                from weblate.trans.propagation import (  # ruff: ignore[import-outside-top-level]
                    refresh_propagation_checks,
                    schedule_propagation_rebuild,
                )

                propagation_only = (
                    not restricted_changed
                    and not project_changed
                    and old.name == self.name
                )
                component_name = (
                    self.name
                    if propagation_only
                    and Component.objects.values_list(
                        "project__workspace__propagation_scope", flat=True
                    ).get(pk=self.pk)
                    == "component_name"
                    else None
                )
                if propagation_only and self.allow_translation_propagation:
                    schedule_propagation_rebuild(self.project, component_name)
                else:
                    refresh_propagation_checks(
                        {
                            project_id
                            for project_id in (self.project_id, old_source_project_id)
                            if project_id is not None
                        },
                        component_name=component_name,
                    )
        if glossary_settings_changed or (create and self.is_glossary):
            transaction.on_commit(
                capture_change_origin(
                    partial(
                        self._update_glossary_configuration,
                        update_checks=glossary_settings_changed,
                        sync_terminology=(
                            glossary_settings_changed
                            and self.is_glossary
                            and not self.restricted
                        ),
                    )
                )
            )
        if restricted_changed and self.restricted:
            # TODO(2028.1): Legacy unattributed shared scopes keep their
            # pre-upgrade behavior until the component backfill processes them.
            # Remove this migration caveat once Weblate no longer supports
            # direct upgrades from 2026 releases.
            self.delete_shared_memory_scope()
        if repository_redirect_changes:
            self.repository_redirect_changes = None
            for field, old_url, canonical_url in repository_redirect_changes:
                self.record_repository_redirect_change(
                    field,
                    old_url,
                    canonical_url,
                )

        if cleanup_conflicting_repository_setup:
            transaction.on_commit(
                capture_change_origin(
                    lambda: self.cleanup_conflicting_repository_setup_alerts(
                        cleanup_configs
                    )
                )
            )

        if create:
            self.install_autoaddon()

        # Ensure source translation is existing, otherwise we might
        # be hitting race conditions between background update and frontend displaying
        # the newly created component
        bool(self.source_translation)

        if settings.CELERY_TASK_ALWAYS_EAGER and not defer_after_save:
            self.after_save(
                changed_git=changed_git,
                changed_setup=changed_setup,
                changed_template=changed_template,
                changed_variant=changed_variant,
                changed_enforced_checks=changed_enforced_checks,
                skip_push=kwargs.get("force_insert", False),
                create=create,
                seed_source_component_id=seed_source_component_id,
                copy_seed_addons=copy_seed_addons,
                seed_author=seed_author,
            )
        else:
            self.queue_background_task(
                component_after_save,
                self.pk,
                changed_git=changed_git,
                changed_setup=changed_setup,
                changed_template=changed_template,
                changed_variant=changed_variant,
                changed_enforced_checks=changed_enforced_checks,
                skip_push=kwargs.get("force_insert", False),
                create=create,
                seed_source_component_id=seed_source_component_id,
                copy_seed_addons=copy_seed_addons,
                seed_author=seed_author,
            )

        if (
            self.old_component_settings["check_flags"] != self.check_flags
            or self.old_component_settings["project_id"] != self.project_id
            or self.old_component_settings["category_id"] != self.category_id
        ):
            transaction.on_commit(
                capture_change_origin(
                    lambda: self.schedule_update_checks(update_state=True)
                )
            )

        self.old_component_settings = self.get_old_component_settings()

        # Invalidate source language cache just to be sure, as it is relatively
        # cheap to update
        self.project.invalidate_source_language_cache()
        for project in self.cached_links:
            project.invalidate_source_language_cache()

        new_full_slug = "/".join(self.get_url_path())
        if old_full_slug is not None and old_full_slug != new_full_slug:
            update_tm = (
                self.rename_automatic_memory_origin(
                    old_full_slug,
                    new_full_slug,
                    old_source_project_id,
                    old_workspace_id,
                )
                or update_tm
            )

        if update_tm:
            import_memory.delay_on_commit(self.project.id, self.pk)

    def _move_unit_labels(self, old: Component, *, using: str) -> None:
        """Reassign this component's labels as part of the project move."""
        original_labels = Label.objects.using(using).filter(project_id=old.project_id)
        source_labels = (
            original_labels.filter(unit__translation__component=self)
            .order_by("pk")
            .distinct()
        )
        if not source_labels:
            return

        source_names = set(original_labels.values_list("name", flat=True))
        component_links = Unit.labels.through.objects.using(using).filter(
            unit__translation__component=self
        )
        for source in source_labels:
            destination = source.get_destination_label(
                self.project_id, old.slug, source_names, using=using
            )
            source_links = component_links.filter(label=source)
            destination_units = component_links.filter(label=destination).values(
                "unit_id"
            )
            source_links.exclude(unit_id__in=destination_units).update(
                label=destination
            )
            # A unit may already have the destination label after an earlier move.
            source_links.delete()

        self.invalidate_cache(serialize_stats=True)

    def rename_automatic_memory_origin(
        self,
        origin: str,
        new_origin: str,
        source_project_id: int | None,
        workspace_id: UUID | None,
    ) -> bool:
        """Rename automatic TM entries when a component origin changes."""
        # ruff: ignore[import-outside-top-level]
        from weblate.memory.models import Memory, MemoryScope

        if source_project_id is None:
            return False

        needs_import = source_project_id != self.project_id and (
            self.contribute_project_tm
            or self.project.contribute_shared_tm
            or self.project.effective_contribute_workspace_tm
        )

        new_workspace_id = self.project.workspace_id
        memory_ids = list(
            Memory.objects.filter(origin=origin)
            .filter(
                Q(scopes__source_project_id=source_project_id)
                | Q(scopes__project_id=source_project_id)
            )
            .distinct()
            .values_list("id", flat=True)
        )
        if not memory_ids:
            return needs_import

        memories = Memory.objects.filter(id__in=memory_ids)
        memories.update(origin=new_origin)
        MemoryScope.objects.filter(
            memory_id__in=memory_ids,
            scope=MemoryScope.SCOPE_PROJECT,
            project_id=source_project_id,
        ).update(project_id=self.project_id)
        MemoryScope.objects.filter(
            memory_id__in=memory_ids,
            source_project_id=source_project_id,
        ).update(source_project_id=self.project_id)
        if source_project_id != self.project_id:
            # Scope rows own visibility after the TM scope migration. Keeping
            # the old project FK on moved rows would let deleting the old
            # project cascade memory now scoped to the new project.
            memories.filter(legacy_project_id=source_project_id).update(
                legacy_project=None
            )
        if workspace_id is not None and new_workspace_id is not None:
            MemoryScope.objects.filter(
                memory_id__in=memory_ids,
                scope=MemoryScope.SCOPE_WORKSPACE,
                workspace_id=workspace_id,
            ).update(workspace_id=new_workspace_id)

        scope_query = Q()
        if not self.contribute_project_tm:
            scope_query |= Q(
                scope=MemoryScope.SCOPE_PROJECT, project_id=self.project_id
            )
        if not self.project.contribute_shared_tm:
            scope_query |= Q(
                scope=MemoryScope.SCOPE_SHARED, source_project_id=self.project_id
            )
        if not self.project.effective_contribute_workspace_tm:
            scope_query |= Q(
                scope=MemoryScope.SCOPE_WORKSPACE,
                source_project_id=self.project_id,
            )
        if scope_query:
            Memory.objects.filter(id__in=memory_ids).delete_scope(
                scope_query, delete_legacy=False
            )
        return needs_import

    def delete_automatic_memory_scopes(
        self,
        origin: str | None = None,
        source_project_id: int | None = None,
        workspace_id: UUID | None = None,
    ) -> None:
        """Remove automatic shared/workspace TM visibility for a component origin."""
        # ruff: ignore[import-outside-top-level]
        from weblate.memory.models import Memory, MemoryScope

        if origin is None:
            origin = self.full_slug
        if source_project_id is None:
            source_project_id = self.project_id
        if workspace_id is None:
            workspace_id = self.project.workspace_id

        scope_query = Q(
            scope=MemoryScope.SCOPE_SHARED,
            source_project_id=source_project_id,
        )
        if workspace_id is not None:
            scope_query |= Q(
                scope=MemoryScope.SCOPE_WORKSPACE,
                workspace_id=workspace_id,
                source_project_id=source_project_id,
            )
        Memory.objects.filter(origin=origin).delete_scope(
            scope_query, delete_legacy=False
        )

    def delete_shared_memory_scope(self) -> None:
        """Remove shared TM scopes contributed by this component."""
        # ruff: ignore[import-outside-top-level]
        from weblate.memory.models import Memory, MemoryScope

        Memory.objects.delete_scope(
            Q(scope=MemoryScope.SCOPE_SHARED, source_component=self),
            delete_legacy=False,
        )

    def clear_changed_pull_request_url(
        self, old: Component, update_fields: Collection[str] | None
    ) -> Collection[str] | None:
        """Discard the cached request when its repository or branches change."""
        if any(
            getattr(old, field) != getattr(self, field)
            and (update_fields is None or field in update_fields)
            for field in ("vcs", "repo", "push", "branch", "push_branch")
        ):
            self.pull_request_url = ""
            if update_fields is not None:
                return {*update_fields, "pull_request_url"}
        return update_fields

    def clear_changed_repository_backlog(
        self, old: Component, update_fields: Collection[str] | None
    ) -> None:
        if old is self:
            return
        previous = RepositoryChanges.push_configuration(old)
        if any(
            (update_fields is None or field in update_fields)
            and value != previous[field]
            for field, value in RepositoryChanges.push_configuration(self).items()
        ):
            self.clear_prefetched_alerts()
            self.__dict__.pop("all_alerts", None)
            RepositoryChanges.clear(self)

    def disable_inheritance_for_changed_settings(
        self, old: Component, update_fields: Collection[str] | None
    ) -> set[str] | None:
        update_fields_set = None if update_fields is None else set(update_fields)
        for field in INHERITABLE_COMPONENT_SETTINGS:
            if should_disable_inheritance(self, old, field):
                inherit = get_inherit_field_name(field)
                setattr(self, inherit, False)
                if update_fields_set is not None:
                    update_fields_set.add(inherit)
        return update_fields_set

    @contextmanager
    def locked_for_update(
        self,
        *,
        queryset: ComponentQuerySet | None = None,
        lock_project_boundary: bool = False,
    ) -> Generator[Component]:
        """
        Lock repository and database row in a consistent order for component writes.

        Some write paths validate or save through repository-backed operations,
        while background revision updates already lock in repository -> row order.
        Reuse the same ordering here to avoid deadlocks while still validating on a
        freshly loaded component instance. Operations scoped to the project's
        workspace can lock that boundary before taking the row lock.
        """
        if queryset is None:
            queryset = Component.objects.all()
        repository = self.repository
        with repository.lock, transaction.atomic():
            if lock_project_boundary:
                from weblate.checks.locks import (  # ruff: ignore[import-outside-top-level]
                    lock_check_projects,
                )

                lock_check_projects({self.project_id}, exclusive=False)
                queryset = queryset.select_related("project__workspace")
            locked_component = queryset.get_for_update(pk=self.pk)
            locked_component.__dict__["repository"] = locked_component.build_repository(
                lock_override=repository.lock
            )
            yield locked_component

    def get_old_component_settings(self) -> OldComponentSettings:
        """
        Capture settings needed for change detection without loading deferred fields.

        Some callers fetch Component objects using only a subset of fields. Reading
        the attributes directly here would trigger additional queries while the
        instance is being initialized or refreshed, so this intentionally prefers
        values already present in __dict__ and falls back to previously captured
        settings.
        """
        current = getattr(self, "old_component_settings", {})
        return {
            "check_flags": self.get_old_component_setting("check_flags", current, ""),
            "project_id": self.get_old_component_setting("project_id", current, None),
            "category_id": self.get_old_component_setting("category_id", current, None),
            "source_language_id": self.get_old_component_setting(
                "source_language_id", current, None
            ),
            "vcs": self.get_old_component_setting("vcs", current, ""),
            "push": self.get_old_component_setting("push", current, ""),
            "push_branch": self.get_old_component_setting("push_branch", current, ""),
            "branch": self.get_old_component_setting("branch", current, ""),
            "repo": self.get_old_component_setting("repo", current, ""),
        }

    def get_old_component_setting(
        self,
        name: str,
        current: OldComponentSettings | dict[str, object],
        default: OldComponentSetting,
    ) -> OldComponentSetting:
        """Read a tracked setting without forcing deferred field evaluation."""
        return cast(
            "OldComponentSetting",
            self.__dict__.get(name, current.get(name, default)),
        )

    @staticmethod
    def get_repository_maintenance_user() -> User:
        """Return the internal identity for automatic repository maintenance."""
        return InternalBot.REPOSITORY.get_user()

    def record_repository_redirect_change(
        self,
        field: str,
        old_url: str,
        canonical_url: str,
    ) -> None:
        """Record an automatic repository URL canonicalization."""
        user = self.get_repository_maintenance_user()
        self.change_set.create(
            action=ActionEvents.COMPONENT_SETTING_CHANGE,
            target=field,
            user=user,
            author=user,
            details={
                "field": field,
                "old": cleanup_repo_url(old_url),
                "target": cleanup_repo_url(canonical_url),
                "automatic": True,
                "reason": "http_redirect",
            },
        )

    def stage_repository_redirect(
        self,
        field: str,
        error: RepositoryRedirectError,
    ) -> bool:
        """Apply a canonical URL to an instance which will be saved later."""
        if getattr(self, field) != error.original_url:
            return False
        if len(error.canonical_url) > REPO_LENGTH:
            return False
        setattr(self, field, error.canonical_url)
        changes = self.repository_redirect_changes
        if changes is None:
            changes = []
            self.repository_redirect_changes = changes
        changes.append((field, error.original_url, error.canonical_url))
        return True

    def persist_repository_redirect(
        self,
        field: str,
        error: RepositoryRedirectError,
    ) -> bool:
        """Atomically persist and audit a canonical URL discovered at runtime."""
        if not self.pk or getattr(self, field) != error.original_url:
            return False
        if len(error.canonical_url) > REPO_LENGTH:
            return False

        repository = self.repository
        with repository.lock, transaction.atomic():
            locked = Component.objects.get_for_update(pk=self.pk)
            if getattr(locked, field) != error.original_url:
                return False
            Component.objects.filter(pk=self.pk).update(**{field: error.canonical_url})
            setattr(self, field, error.canonical_url)
            repository.configure_remote(
                self.repo,
                self.push,
                self.branch,
            )
            self.record_repository_redirect_change(
                field,
                error.original_url,
                error.canonical_url,
            )
            RepositoryChanges.clear(self)
        return True

    def apply_repository_redirect(
        self,
        field: str,
        error: RepositoryRedirectError,
        *,
        during_validation: bool = False,
    ) -> bool:
        """Apply a canonical URL in either validation or runtime context."""
        if self.pk and not during_validation:
            return self.persist_repository_redirect(field, error)
        if not self.stage_repository_redirect(field, error):
            return False
        self.repository.configure_remote(
            self.repo,
            self.push,
            self.branch,
        )
        return True

    def refresh_from_db(self, *args, **kwargs) -> None:
        super().refresh_from_db(*args, **kwargs)
        self.__dict__.pop("full_slug", None)
        self.invalidate_path_cache()
        self.drop_repository_cache()
        self.drop_template_store_cache()
        self.drop_key_filter_cache()
        self.drop_file_format_cache()
        self.__dict__.pop("file_format_flags", None)
        self._template_check_done = False
        self.old_component_settings = self.get_old_component_settings()

    def prepare_seed_from_component(
        self,
        source_component_id: int,
        *,
        copy_addons: bool,
        seed_author: str | None,
    ) -> None:
        """Store transient seed settings for processing in after_save."""
        self.seed_source_component_id = source_component_id
        self.copy_seed_addons = copy_addons
        self.seed_author = seed_author

    @cached_property
    def cached_links(self) -> models.QuerySet[Project]:
        return self.links.all()

    def generate_changes(
        self, old: Component, update_fields: Collection[str] | None = None
    ) -> None:
        def getvalue(base, attribute):
            result = getattr(base, attribute)
            if result is None:
                return ""
            # Use slug for Category/Project instances
            return getattr(result, "slug", result)

        tracked = (
            ("license", ActionEvents.LICENSE_CHANGE),
            ("agreement", ActionEvents.AGREEMENT_CHANGE),
            ("slug", ActionEvents.RENAME_COMPONENT),
            ("category", ActionEvents.MOVE_COMPONENT),
            ("project", ActionEvents.MOVE_COMPONENT),
        )
        for attribute, action in tracked:
            if not should_track_field(self, attribute, update_fields):
                continue
            old_value = getvalue(old, attribute)
            current_value = getvalue(self, attribute)

            if old_value != current_value:
                self.change_set.create(
                    action=action,
                    old=old_value,
                    target=current_value,
                    user=get_acting_user(),
                )
        log_setting_changes(
            self,
            old,
            self.AUDIT_SETTINGS,
            ActionEvents.COMPONENT_SETTING_CHANGE,
            get_acting_user(),
            update_fields,
        )

    def install_autoaddon(self) -> None:
        """Installs automatically enabled addons from file format."""
        # ruff: ignore[import-outside-top-level]
        from weblate.addons.models import ADDONS

        for name, configuration in chain(
            self.file_format_cls.autoaddon.items(), settings.DEFAULT_ADDONS.items()
        ):
            try:
                addon = ADDONS[name]
            except KeyError:
                self.log_warning("could not enable addon %s, not found", name)
                continue

            component = self
            if addon.repo_scope and self.linked_component:
                component = self.linked_component

            if component.addon_set.filter(name=name).exists():
                component.log_warning(
                    "could not enable addon %s, already installed", name
                )
                continue

            if addon.has_settings():
                form = addon.get_add_form(None, component=component, data=configuration)
                if form is None:
                    raise TypeError
                if not form.is_valid():
                    component.log_warning(
                        "could not enable addon %s, invalid settings", name
                    )
                    continue

            if not addon.can_install(component=component):
                component.log_warning("could not enable addon %s, not compatible", name)
                continue

            component.log_info("enabling addon %s", name)
            # Running is disabled now, it is triggered in after_save
            try:
                addon.create(
                    component=component,
                    run=False,
                    configuration=configuration,
                    acting_user=get_acting_user(),
                )
            except ValidationError as error:
                component.log_warning("could not enable addon %s: %s", name, error)

    def create_glossary(self) -> None:
        project = self.project

        # Does glossary already exist?
        if (
            self.is_glossary
            or project.all_glossaries
            or len(project.child_components) > 2
        ):
            return

        component_names = {component.name for component in project.child_components}
        component_slugs = {component.slug for component in project.child_components}
        if "Glossary" in component_names or "glossary" in component_slugs:
            return
        # Categories share the URL slugs and repository paths with components
        if project.category_set.filter(category=None, slug__iexact="glossary").exists():
            return

        # Create glossary component
        project.scratch_create_component(
            project.name if project.name not in component_names else "Glossary",
            "glossary",
            self.source_language,
            "tbx",
            is_glossary=True,
            has_template=False,
            allow_translation_propagation=False,
            license=self.effective_license,
            acting_user=get_acting_user(),
        )

    @cached_property
    def lock(self):
        # Serializes component-wide creation/import operations. Existing string
        # updates should rely on row locks, and check refreshes use checks_lock.
        return WeblateLock(
            scope=LockScope.COMPONENT_UPDATE,
            key=self.pk,
            timeout=5,
            origin=self.full_slug,
        )

    @cached_property
    def checks_lock(self):
        return WeblateLock(
            scope=LockScope.COMPONENT_CHECKS,
            key=self.pk,
            timeout=5,
            origin=self.full_slug,
        )

    @cached_property
    def update_key(self) -> str:
        return f"component-update-{self.pk}"

    @cached_property
    def repository_operation_update_key(self) -> str:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository import get_repository_operation_update_key

        return get_repository_operation_update_key(self.pk)

    @cached_property
    def commit_task_key(self) -> str:
        return f"component-commit-{self.effective_repo_component.pk}"

    @cached_property
    def commit_task_reschedule_key(self) -> str:
        return f"component-commit-reschedule-{self.effective_repo_component.pk}"

    def delete_background_task(self) -> None:
        delete_task_metadata(cache.get(self.update_key))
        cache.delete(self.update_key)

    def store_background_task(self, task=None) -> None:
        if task is None:
            # Inline scans can belong to a task with its own polling scope.
            if not current_task or not getattr(
                current_task, "track_as_component_task", True
            ):
                return
            task = current_task.request
        cache.set(self.update_key, task.id, BACKGROUND_TASK_TTL)
        store_task_metadata(task.id, component_id=self.pk)

    def queue_background_task(self, task, /, *args, **kwargs) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import (
            repository_task_deferred_background_tasks,
        )

        @capture_change_origin
        def publish() -> None:
            self.store_background_task(task.delay(*args, **kwargs))

        deferred = repository_task_deferred_background_tasks.get()
        if deferred is None:
            transaction.on_commit(publish)
        else:
            transaction.on_commit(
                capture_change_origin(lambda: deferred.append(publish))
            )

    @staticmethod
    def get_current_task_id() -> str | None:
        if not current_task:
            return None
        return getattr(current_task.request, "id", None)

    def delete_commit_task(
        self, *, clear_reschedule: bool = True, require_match: bool = False
    ) -> bool:
        task_id = cache.get(self.commit_task_key)
        if require_match and task_id != self.get_current_task_id():
            return False
        if task_id:
            delete_task_metadata(task_id)
        cache.delete(self.commit_task_key)
        if clear_reschedule:
            cache.delete(self.commit_task_reschedule_key)
        return True

    def finish_commit_task(self) -> CommitTaskPayload | None:
        if not self.delete_commit_task(clear_reschedule=False, require_match=True):
            return None
        payload = cache.get(self.commit_task_reschedule_key)
        cache.delete(self.commit_task_reschedule_key)
        if isinstance(payload, dict):
            return cast("CommitTaskPayload", payload)
        return None

    @perform_on_link
    def queue_commit_pending(
        self,
        reason: str,
        *,
        user_id: int | None = None,
        force_scan: bool = False,
        previous_head: str | None = None,
        deduplicate: bool = True,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import perform_commit

        @capture_change_origin
        def schedule_commit() -> None:
            actor = get_acting_user()
            payload: CommitTaskPayload = {
                "reason": reason,
                "user_id": user_id,
                "force_scan": force_scan,
                "previous_head": previous_head,
                "origin": get_change_origin(),
                "acting_user_id": actor.pk if actor is not None else None,
            }
            task_kwargs = {
                "user_id": user_id,
                "force_scan": force_scan,
                "previous_head": previous_head,
            }
            if settings.CELERY_TASK_ALWAYS_EAGER:
                self.log_info("scheduling commit")
                perform_commit.delay(self.pk, reason, **task_kwargs)
                return

            task_id = uuid()
            if deduplicate:
                task_added = cache.add(
                    self.commit_task_key, task_id, BACKGROUND_TASK_TTL
                )
                if not task_added:
                    cache.set(
                        self.commit_task_reschedule_key,
                        payload,
                        BACKGROUND_TASK_TTL,
                    )
                    self.log_info("skipped commit scheduling: commit already scheduled")
                    return
            else:
                cache.set(self.commit_task_key, task_id, BACKGROUND_TASK_TTL)

            self.log_info("scheduling commit")
            store_task_metadata(task_id, component_id=self.pk)
            try:
                perform_commit.apply_async(
                    args=(self.pk, reason),
                    kwargs=task_kwargs,
                    task_id=task_id,
                )
            except Exception:
                self.delete_commit_task()
                raise

        if settings.CELERY_TASK_ALWAYS_EAGER:
            schedule_commit()
        else:
            transaction.on_commit(schedule_commit)

    @cached_property
    def background_task_id(self):
        return self.select_background_task_id(
            cache.get_many((self.update_key, self.repository_operation_update_key))
        )

    def select_background_task_id(self, task_ids: dict[str, str]) -> str | None:
        repository_task_id = task_ids.get(self.repository_operation_update_key)
        background_task_id = task_ids.get(self.update_key)
        if repository_task_id and background_task_id:
            if not AsyncResult(repository_task_id).ready():
                return repository_task_id
            return background_task_id
        return repository_task_id or background_task_id

    @cached_property
    def background_task(self):
        task_id = self.background_task_id
        if not task_id:
            return None
        return AsyncResult(task_id)

    def progress_step(self, progress=None) -> None:
        # No task (for example eager mode)
        if not current_task or not current_task.request.id:
            return
        # Operate on linked component if needed
        if self.translations_count == -1:
            if self.linked_component:
                self.linked_component.progress_step(progress)
            return
        # Calculate progress for translations
        if progress is None:
            self.translations_progress += 1
            progress = 100 * self.translations_progress // self.translations_count
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import repository_task_progress_scope

        if (scope := repository_task_progress_scope.get()) is not None:
            completed, total = scope
            progress = (100 * completed + progress) // total
        # Store task state
        current_task.update_state(
            state="PROGRESS", meta={"progress": progress, "component": self.pk}
        )

    def store_log(
        self,
        slug,
        msg,
        *args,
        origin_component: Component | None = None,
        sensitive: bool = False,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ) -> None:
        origin_component = origin_component or self
        if self.translations_count == -1 and self.linked_component:
            self.linked_component.store_log(
                slug,
                msg,
                *args,
                origin_component=origin_component,
                sensitive=sensitive,
                public_message=public_message,
                dependencies=dependencies,
            )
            return
        if current_task and current_task.request.id:
            from weblate.utils.task_log import append_task_log, make_task_log_entry  # ruff: ignore[import-outside-top-level]

            if origin_component.pk is None:
                return
            task_id = str(current_task.request.id)
            suffix = (
                slug[len(origin_component.full_slug) :]
                if slug.startswith(f"{origin_component.full_slug}/")
                else ""
            )
            if public_message is not None:
                append_task_log(
                    task_id,
                    make_task_log_entry(
                        origin_component, public_message, suffix=suffix
                    ),
                )
            append_task_log(
                task_id,
                make_task_log_entry(
                    origin_component,
                    msg % args,
                    suffix=suffix,
                    sensitive=sensitive,
                    dependencies=dependencies,
                ),
            )
        else:
            self.logs.append(f"{slug}: {msg % args}")

    def log_hook(
        self,
        level,
        msg,
        *args,
        sensitive: bool = False,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ) -> None:
        if level != "DEBUG":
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
            self.store_log(
                self.full_slug,
                msg,
                *args,
                sensitive=sensitive,
                public_message=public_message,
                dependencies=dependencies,
            )

    def get_progress(self, user: User | None = None):
        task = self.background_task
        if task is None:
            return 100, []
        progress = get_task_progress(task)
        return (progress, get_visible_task_log(task.id, user) if user else [])

    def in_progress(self) -> bool:
        return (
            not settings.CELERY_TASK_ALWAYS_EAGER
            and self.background_task is not None
            and not self.background_task.ready()
        )

    def get_source_translation(self):
        """
        Return source translation object if it exists.

        In some cases we do not want to create source translation object as
        source_translation property does, but we want to utilize its cache.
        """
        if "source_translation" in self.__dict__:
            return self.__dict__["source_translation"]
        try:
            result = self.translation_set.get(language_id=self.source_language_id)
        except ObjectDoesNotExist:
            return None
        result.sync_readonly_check_flag()
        self.__dict__["source_translation"] = result
        return result

    def get_source_plural(self) -> Plural:
        # This should probably use self.template_store.get_plural for monolingual
        # translations, but the testsuite relies on the file not being present.
        return self.file_format_cls.get_plural_by_preference(self.source_language)

    @cached_property
    def source_translation(self):
        # This is basically copy of get_or_create, but avoids additional
        # SQL query to get source_language in case the source translation
        # already exists. The source_language is only fetched in the slow
        # path when creating the translation.
        language = self.source_language
        try:
            result = self.translation_set.select_related("plural").get(
                language=language
            )
        except ObjectDoesNotExist:
            try:
                with transaction.atomic():
                    translation = self.translation_set.model(
                        component=self,
                        language=language,
                        filename=self.template,
                        plural=self.get_source_plural(),
                        language_code=language.code,
                    )
                    translation.sync_readonly_check_flag(save=False)
                    return self.translation_set.create(
                        language=language,
                        check_flags=translation.check_flags,
                        filename=self.template,
                        plural=translation.plural,
                        language_code=language.code,
                    )
            except IntegrityError:
                try:
                    result = self.translation_set.get(
                        language_id=self.source_language_id
                    )
                except self.translation_set.model.DoesNotExist:
                    pass
                else:
                    result.sync_readonly_check_flag()
                    return result
                raise
        else:
            result.language = language
            result.sync_readonly_check_flag()
            return result

    def preload_sources(self, sources=None) -> None:
        """Preload source objects to improve performance on load."""
        if sources is not None:
            self._sources = sources
        else:
            self._sources = {
                source.id_hash: source
                for source in self.source_translation.unit_set.all()
            }
        self._sources_prefetched = True

    def get_all_sources(self):
        if not self._sources_prefetched:
            self.preload_sources()
        return list(self._sources.values())

    def unload_sources(self) -> None:
        self._sources = {}
        self._sources_prefetched = False

    def _process_new_source(
        self, source: Unit, *, save: bool = True, user: User | None = None
    ) -> Change:
        # Avoid fetching empty list of checks from the database
        source.all_checks = []
        source.source_updated = True
        user = user or self.get_update_user(None)
        change = source.generate_change(
            user,
            user,
            ActionEvents.NEW_SOURCE,
            check_new=False,
            save=save,
        )
        self.updated_sources.add(source.id)
        return change

    def bulk_create_sources(
        self,
        attributes_list: list[UnitAttributesDict],
        *,
        create_unit_change_action: ActionEvents = ActionEvents.NEW_UNIT_REPO,
        user: User | None = None,
    ) -> None:
        """Ensure that all sources are stored in the database."""
        # Make sure we load all the sources
        if not self._sources_prefetched:
            self.preload_sources()

        # Filter out missing ones
        missing = [
            attributes
            for attributes in attributes_list
            if attributes["id_hash"] not in self._sources
        ]

        if not missing:
            return

        # Bulk create
        # Needs to be in sync with Unit.update_source_unit
        units = [
            Unit(
                translation=self.source_translation,
                id_hash=attributes["id_hash"],
                source=attributes["source"],
                target=attributes["source"],
                context=attributes["context"],
                position=attributes["pos"],
                note=attributes["note"],
                location=attributes["location"],
                explanation=attributes["source_explanation"],
                flags=attributes["flags"].format_for_storage(),
                details={
                    "tbx_terms": {
                        side: deepcopy(attributes["tbx_terms"]["source"])
                        for side in ("source", "target")
                    },
                    "tbx_flags": attributes["tbx_flags"],
                }
                if attributes["tbx_terms"] is not None
                else {},
                num_words=count_words(attributes["source"], self.source_language),
                state=STATE_TRANSLATED
                if self.template and self.edit_template
                else STATE_READONLY,
            )
            for attributes in missing
        ]
        Unit.objects.bulk_create(units)

        changes: list[Change] = []

        for unit in units:
            # Fill in source_unit
            unit.source_unit = unit

            # Track in local cache
            self._sources[unit.id_hash] = unit

            # Postprocess and create change
            change = self._process_new_source(unit, save=False, user=user)
            if create_unit_change_action == ActionEvents.NEW_UNIT_UPLOAD:
                change.action = ActionEvents.NEW_SOURCE_UPLOAD
            elif create_unit_change_action == ActionEvents.NEW_UNIT_REPO:
                change.action = ActionEvents.NEW_SOURCE_REPO
            changes.append(change)

        # Set the self-referencing source_unit in one SQL expression instead
        # of building a large per-row CASE statement via bulk_update().
        Unit.objects.filter(pk__in=[unit.pk for unit in units]).update(
            source_unit_id=F("id")
        )

        # Store changes in the database
        Change.objects.bulk_create(changes)

    def get_source(self, id_hash, create=None):
        """Get source info with caching."""
        # Preload sources when creating units
        if not self._sources_prefetched and create:
            self.preload_sources()

        try:
            return self._sources[id_hash]
        except KeyError:
            source_units = self.source_translation.unit_set
            if not self._sources_prefetched:
                # Fetch one by one for case getting for single unit, if not prefetch
                # was done, this will raise an exception in case of error
                source = source_units.get(id_hash=id_hash)
            elif create:
                # Create in case of parsing translations
                # Set correct state depending on template editing
                if self.template and self.edit_template:
                    create["state"] = STATE_TRANSLATED
                else:
                    create["state"] = STATE_READONLY

                # Create source unit
                source = Unit(
                    translation=self.source_translation, id_hash=id_hash, **create
                )
                source.fill_new_unit_cache()
                source.save(force_insert=True, only_save=True)
                self._process_new_source(source)
            else:
                # We are not supposed to create new one
                msg = "Could not find source unit"
                raise Unit.DoesNotExist(msg) from None

            self._sources[id_hash] = source
            return source

    @property
    def filemask_re(self):
        # We used to rely on fnmask.translate here, but since Python 3.9
        # it became super optimized beast producing regexp with possibly
        # several groups making it hard to modify later for our needs.
        result: list[str] = []
        raw: list[str] = []

        def append(text: str | None) -> None:
            if raw:
                result.append(re.escape("".join(raw)))
                raw.clear()
            if text is not None:
                result.append(text)

        for char in self.filemask:
            if char == ".":
                append(r"\.")
            elif char == "*":
                append("([^/]*)")
            else:
                raw.append(char)
        append(None)
        expression = "".join(result)
        return compile_generated_regex(f"^{expression}$")

    def _match_filemask(self, path: str) -> regex.Match | None:
        try:
            return regex_match(self.filemask_re, path)
        except TimeoutError as error:
            raise FileMaskTimeoutError from error

    def get_url_path(self) -> tuple[str, ...]:
        parent = self.category or self.project
        return (*parent.get_url_path(), self.slug)

    def get_widgets_url(self) -> str:
        """Return absolute URL for widgets."""
        return f"{self.project.get_widgets_url()}?component={self.pk}"

    def get_share_url(self) -> str:
        """Return absolute shareable URL."""
        return self.project.get_share_url()

    @property
    def effective_repo_component(self) -> Component:
        linked = self.linked_component
        if linked is not None:
            if linked.project_id == self.project_id:
                linked.project = self.project
            return linked
        return self

    @property
    def effective_push_on_commit(self) -> bool:
        return self.effective_repo_component.push_on_commit

    @property
    def effective_push_on_update(self) -> bool:
        return self.effective_repo_component.push_on_update

    @property
    def effective_commit_pending_age(self) -> int:
        return self.effective_repo_component.commit_pending_age

    @property
    def effective_auto_lock_error(self) -> bool:
        return self.effective_repo_component.auto_lock_error

    def refresh_linked_component(self) -> None:
        """Refresh linked repository target and dependent caches."""
        cached_path = self.__dict__.get("full_path")
        cached_repository = self.__dict__.get("repository")

        try:
            self.linked_component = Component.objects.get_linked(self.repo)
        except Component.MultipleObjectsReturned as error:
            raise ValidationError(
                {"repo": gettext("The linked repository path is ambiguous.")}
            ) from error
        current_path = self._get_path()

        if cached_path is not None and cached_path != current_path:
            self.invalidate_path_cache()
        if cached_repository is not None and cached_repository.path != current_path:
            self.drop_repository_cache()

    @perform_on_link
    def _get_path(self):
        """Return full path to component VCS repository."""
        return self._validation_checkout or super()._get_path()

    _validation_checkout: str | None = None

    def validate_new_checkout(self, path: str) -> None:
        """Validate a staged checkout. Publication checks its final name and constraints."""
        self._validation_checkout = path
        self.invalidate_path_cache()
        try:
            self.full_clean(validate_constraints=False)
        finally:
            self._validation_checkout = None
            self.invalidate_path_cache()
            self.drop_repository_cache()
            self.drop_template_store_cache()

    @perform_on_link
    def has_push_configuration(self):
        return bool(self.push)

    @perform_on_link
    def can_push(self):
        """Return true if push is possible for this component."""
        return self.has_push_configuration() or not self.repository_class.needs_push_url

    @property
    def is_repo_link(self):
        """Check whether a repository is just a link to another one."""
        return is_repo_link(self.repo)

    @property
    def is_repo_local(self) -> bool:
        """Check whether a repository is local-only."""
        return self.vcs == "local"

    @property
    def repository_class(self) -> type[Repository]:
        try:
            return VCS_REGISTRY[self.vcs]
        except KeyError as error:
            msg = f"Component using VCS {self.vcs}, but it is not configured"
            raise ImproperlyConfigured(msg) from error

    def build_repository(
        self, *, lock_override: RepositoryLock | None = None
    ) -> Repository:
        if self.linked_component is not None:
            repository = self.linked_component.repository
        else:
            repository = self.repository_class(
                self.full_path, branch=self.branch, component=self
            )
        if lock_override is not None:
            repository.lock.replace_lock_if_matching(lock_override)
        return repository

    @cached_property
    def repository(self) -> Repository:
        """Get VCS repository object."""
        return self.build_repository()

    @perform_on_link
    def get_last_remote_commit(self) -> CommitInfo | None:
        """Return latest locally known remote commit."""
        if self.is_repo_local or not is_valid_revision_hash(self.remote_revision):
            return None
        try:
            return self.repository.get_revision_info(self.remote_revision)
        except RepositoryError:
            return None

    def get_last_commit(self) -> CommitInfo | None:
        """Return latest locally known remote commit."""
        if self.is_repo_local or not is_valid_revision_hash(self.local_revision):
            return None
        try:
            return self.repository.get_revision_info(self.local_revision)
        except RepositoryError:
            return None

    @perform_on_link
    def get_repo_url(self):
        """Return link to repository."""
        if not settings.HIDE_REPO_CREDENTIALS:
            return self.repo
        return cleanup_repo_url(self.repo)

    @perform_on_link
    def get_repo_branch(self):
        """Return branch in repository."""
        return self.branch

    @perform_on_link
    def get_export_url(self):
        """Return URL of exported VCS repository."""
        return self.git_export

    def get_repoweb_link(
        self,
        filename: str,
        line: str,
        template: str | None = None,
        user: User | None = None,
        is_translation: bool = False,
        editor_template: bool = False,
    ):
        """
        Generate link to source code browser for given file and line.

        For linked repositories, it is possible to override the linked repository path
        here.
        """
        if editor_template and template:
            # This template comes from the viewer's profile. Repository-owner
            # details and linked children might be hidden from that viewer.
            branch = ""
            source = self
            visited: set[int | None] = set()
            while (
                user
                and source.pk not in visited
                and user.can_access_component(source)
                and user.has_perm("vcs.view", source)
            ):
                visited.add(source.pk)
                if source.linked_component is None:
                    branch = source.branch
                    break
                source = source.linked_component
            try:
                return render_template(
                    template,
                    filename=urlquote(filename),
                    line=urlquote(line),
                    branch=urlquote(branch),
                )
            except TemplateSyntaxError:
                log_handled_exception(
                    "Could not render repository browser or editor link",
                    extra_log=self.full_slug,
                )
                return None
        if not template:
            if is_translation and self.repoweb_translations:
                template = self.repoweb_translations
            elif self.repoweb:
                template = self.repoweb
            elif user and user.has_perm("vcs.view", self):
                template = getattr(
                    self,
                    f"get_{self.vcs}_repoweb_template",
                    self.get_git_repoweb_template,
                )()
        if self.linked_component is not None:
            return self.linked_component.get_repoweb_link(
                filename,
                line,
                template,
                user=user or get_acting_user(),
                is_translation=is_translation,
            )
        if not template:
            if filename.startswith("https://"):
                return filename
            return None

        try:
            return render_template(
                template,
                filename=urlquote(filename),
                line=urlquote(line),
                branch=urlquote(self.branch),
                component=self,
                component_linked_children=[],
            )
        except TemplateSyntaxError:
            log_handled_exception(
                "Could not render repository browser or editor link",
                extra_log=self.full_slug,
            )
            return None

    def get_git_repoweb_template(self):
        """Return the template link for a specific vcs."""
        repo = self.repo
        if repo == "local:":
            return None

        parsed_url = urlparse(repo)

        # Make sure this is a string
        parsed_hostname = parsed_url.hostname or ""

        if repo.startswith("git@bitbucket.org") or parsed_hostname == "bitbucket.org":
            return self.get_bitbucket_git_repoweb_template()

        if repo.startswith("git@github.com") or parsed_hostname == "github.com":
            return self.get_github_repoweb_template()

        if parsed_hostname == "pagure.io":
            return self.get_pagure_repoweb_template()

        if (
            repo.startswith("git@ssh.dev.azure.com:v3")
            or parsed_hostname == "dev.azure.com"
            or parsed_hostname.endswith(".visualstudio.com")
        ):
            return self.get_azure_repoweb_template()

        return None

    def get_clean_slug(self, slug):
        if slug.endswith(".git"):
            return slug[:-4]
        return slug

    def get_bitbucket_git_repoweb_template(self) -> str | None:
        owner, slug, matches = None, None, None
        domain = "bitbucket.org"
        matches = re.match(BITBUCKET_GIT_REPOS_REGEXP[0], self.repo)
        if matches is None:
            matches = re.match(BITBUCKET_GIT_REPOS_REGEXP[1], self.repo)
        if matches:
            owner = matches.group(1)
            slug = self.get_clean_slug(matches.group(2))
        if owner and slug:
            return f"https://{domain}/{owner}/{slug}/blob/{REPOWEB_BRANCH}/{REPOWEB_FILENAME}#{REPOWEB_LINE}"

        return None

    def get_github_repoweb_template(self) -> str | None:
        owner, slug, matches = None, None, None
        domain = "github.com"
        matches = re.match(GITHUB_REPOS_REGEXP[0], self.repo)
        if matches is None:
            matches = re.match(GITHUB_REPOS_REGEXP[1], self.repo)
        if matches:
            owner = matches.group(1)
            slug = self.get_clean_slug(matches.group(2))
        if owner and slug:
            return f"https://{domain}/{owner}/{slug}/blob/{REPOWEB_BRANCH}/{REPOWEB_FILENAME}#L{REPOWEB_LINE}"

        return None

    def get_pagure_repoweb_template(self) -> str | None:
        owner, slug = None, None
        domain = "pagure.io"
        if matches := re.match(PAGURE_REPOS_REGEXP[0], self.repo):
            owner = matches.group(1)
            slug = matches.group(2)

        if owner and slug:
            return f"https://{domain}/{owner}/{slug}/blob/{REPOWEB_BRANCH}/f/{REPOWEB_FILENAME}/#_{REPOWEB_LINE}"

        return None

    def get_azure_repoweb_template(self) -> str | None:
        organization, project, repository, matches = None, None, None, None
        domain = "dev.azure.com"
        matches = re.match(AZURE_REPOS_REGEXP[0], self.repo)
        if matches is None:
            matches = re.match(AZURE_REPOS_REGEXP[1], self.repo)
        if matches is None:
            matches = re.match(AZURE_REPOS_REGEXP[2], self.repo)
        if matches is None:
            matches = re.match(AZURE_REPOS_REGEXP[3], self.repo)

        if matches:
            organization = matches.group(1)
            project = matches.group(2)
            repository = matches.group(3)

        if organization and project and repository:
            return f"https://{domain}/{organization}/{project}/_git/{repository}/blob/{REPOWEB_BRANCH}/{REPOWEB_FILENAME}#L{REPOWEB_LINE}"

        return None

    def error_text(self, error: RepositoryError, *, localize: bool = True) -> str:
        """Return text message for a RepositoryError."""
        return sanitize_backend_error_message(
            error.get_message(gettext if localize else None),
            repo_urls=(self.repo, self.push),
            extra_paths=(self.full_path,),
        )

    def get_repository_alert_details(
        self, error: RepositoryError
    ) -> RepositoryAlertDetails:
        """Build persistent, locale-independent repository alert details."""
        error_text = sanitize_backend_error_message(
            error.get_message(),
            repo_urls=(self.repo, self.push),
            extra_paths=(self.full_path,),
            url_placeholder="...",
        )
        stored_error: str | RepositoryStructuredError
        if isinstance(error, RepositoryInternalError):
            stored_error = error.get_stored_error()
            if params := stored_error.get("params"):
                stored_error["params"] = {
                    key: sanitize_backend_error_message(
                        value,
                        repo_urls=(self.repo, self.push),
                        extra_paths=(self.full_path,),
                        url_placeholder="...",
                    )
                    for key, value in params.items()
                }
        else:
            stored_error = error_text
        diagnoses: list[RepositoryDiagnosis] = []
        seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
        candidates: list[RepositoryDiagnosis] = [
            *error.diagnoses,
            *get_repository_error_diagnoses(error_text),
        ]
        # Git errors may come from a remote hook or global configuration.
        # Persist checkout guidance only when the local Git checkout confirms it.
        if (
            is_possible_checkout_error(error_text)
            and isinstance(self.repository, GitRepository)
            and not any(
                diagnosis["code"] in {"checkout_missing", "checkout_invalid"}
                for diagnosis in candidates
            )
        ) and (checkout_code := self.repository.diagnose_checkout_error()):
            candidates.append({"code": checkout_code})
        for diagnosis in candidates:
            params = diagnosis.get("params", {})
            key = (diagnosis["code"], tuple(sorted(params.items())))
            if key in seen:
                continue
            seen.add(key)
            if params:
                diagnosis = {
                    "code": diagnosis["code"],
                    "params": {
                        key: sanitize_backend_error_message(
                            value,
                            repo_urls=(self.repo, self.push),
                            extra_paths=(self.full_path,),
                            url_placeholder="...",
                        )
                        for key, value in params.items()
                    },
                }
            diagnoses.append(diagnosis)
        return {"error": stored_error, "diagnoses": diagnoses}

    @staticmethod
    def ssh_host_key_error(*, mismatch: bool) -> ValidationError:
        if mismatch:
            message = gettext(
                "The SSH host key for the repository has changed. A server administrator must verify the new fingerprint before replacing the stored host key."
            )
        else:
            message = gettext(
                "Could not verify the SSH host key. A server administrator must verify and add it."
            )
        return ValidationError({"repo": ValidationError(message, code="ssh_host_key")})

    def add_ssh_host_key(self) -> None:
        """
        Add SSH key for current repo as trusted.

        This is essentially a TOFU approach.
        """
        repository = self.repository

        def add(repo: str) -> None:
            self.log_info("checking SSH host key")
            try:
                target = repository.validate_remote_url(repo)
            except RepositoryError as error:
                self.log_info(
                    "skipping SSH key for invalid repository URL: %s",
                    self.error_text(error),
                    sensitive=True,
                    public_message="skipping SSH key for invalid repository URL",
                )
                return
            if target is None or target.scheme != "ssh":
                return
            if target.requires_pinning:
                hostname, port, host_key_alias = target.hostname, target.port, None
            else:
                try:
                    connection = resolve_ssh_connection(
                        target.hostname, target.ssh_username, target.ssh_explicit_port
                    )
                except ValidationError as error:
                    self.log_info(
                        "could not resolve SSH host key destination: %s",
                        "; ".join(error.messages),
                        sensitive=True,
                        public_message="could not resolve SSH host key destination",
                    )
                    return
                hostname, port, host_key_alias = (
                    connection.hostname,
                    connection.port,
                    connection.host_key_alias,
                )
            if has_host_key(hostname, port, host_key_alias):
                self.log_info(
                    "not adding SSH host key for already known host",
                )
                return
            self.log_info(
                "adding SSH host key for %s:%s",
                hostname,
                port,
                sensitive=True,
                public_message="adding SSH host key",
            )
            add_host_key(
                None,
                hostname,
                port,
                restrict_private=target.requires_pinning,
                validated_addresses=(
                    target.addresses if target.requires_pinning else None
                ),
                **({"host_key_alias": host_key_alias} if host_key_alias else {}),
            )

        add(self.repo)
        if self.push:
            add(self.push)
        if isinstance(repository, GitMergeRequestBase):
            with suppress(RepositoryError):
                add(repository.get_fork_push_url())

    def handle_update_error(self, error_text: str, retry: bool) -> None:
        if is_ssh_host_key_mismatch_error(error_text):
            raise self.ssh_host_key_error(mismatch=True)
        if is_ssh_host_key_verification_error(error_text):
            if retry:
                # Add ssh key and retry
                self.add_ssh_host_key()
                return
            raise self.ssh_host_key_error(mismatch=False)
        if "terminal prompts disabled" in error_text:
            raise ValidationError(
                {
                    "repo": gettext(
                        "The repository requires authentication, please specify "
                        "credentials in the URL or use SSH access instead."
                    )
                }
            )
        raise ValidationError(
            {"repo": gettext("Could not fetch the repository: %s") % error_text}
        )

    @perform_on_link
    def update_remote_repository(self) -> tuple[str | None, RepositoryError | None]:
        with self.repository.lock:
            start = time.monotonic()
            try:
                previous_revision = self.repository.last_remote_revision
            except RepositoryError:
                previous_revision = None
            try:
                self.repository.update_remote()
            except RepositoryError as error:
                report_error(
                    "Could not update the repository",
                    project=self.project,
                    skip_error_reporting=not settings.DEBUG,
                )
                return previous_revision, error
            timediff = time.monotonic() - start
            self.log_info("update took %.2f seconds", timediff)
            return previous_revision, None

    @perform_on_link
    def update_remote_branch(
        self,
        validate: bool = False,
        retry: bool = True,
        user: User | None = None,
    ) -> bool:
        """Pull from remote repository."""
        user = user or self.get_update_user(None)
        # Update
        self.log_info("updating repository")
        previous_revision, error = self.update_remote_repository()
        if error is not None:
            if (
                retry
                and isinstance(error, RepositoryRedirectError)
                and self.apply_repository_redirect(
                    "repo",
                    error,
                    during_validation=validate,
                )
            ):
                return self.update_remote_branch(
                    validate,
                    retry=False,
                    user=user,
                )
            error_text = self.error_text(error)
            self.log_error(
                "repository update failed: %s",
                error_text,
                public_message="Repository update attempt failed.",
            )
            if validate and retry and should_auto_add_ssh_host_key(error_text):
                self.handle_update_error(error_text, retry)
                return self.update_remote_branch(True, False, user=user)
            if self.id and not validate:
                details = {"error": error_text, "branch": self.branch}
                if previous_revision is not None:
                    details["previous_remote_revision"] = previous_revision
                self.change_set.create(
                    action=ActionEvents.FAILED_REMOTE_UPDATE,
                    target=error_text,
                    user=user,
                    author=user,
                    details=details,
                )
            if validate:
                if self._validation_checkout is not None:
                    raise error
                self.handle_update_error(error_text, retry)
                return self.update_remote_branch(True, False, user=user)
            if self.id:
                self.add_alert(
                    "UpdateFailure", **self.get_repository_alert_details(error)
                )
            return False

        for line in self.repository.last_output.splitlines():
            self.log_debug("update: %s", line)
        try:
            # This can actually fail without a remote repo
            remote_revision = self.repository.last_remote_revision
        except RepositoryError:
            remote_revision = None
        if previous_revision and remote_revision:
            if previous_revision == remote_revision:
                self.log_info("repository up to date at %s", previous_revision)
            else:
                self.log_info(
                    "repository updated from %s to %s",
                    previous_revision,
                    remote_revision,
                )
        if self.id and not validate:
            self.delete_alert("UpdateFailure")
            RepositoryChanges.clear_if_pushed(self)
            if remote_revision and previous_revision != remote_revision:
                with transaction.atomic():
                    Component.objects.get_for_update(pk=self.pk)
                    self.remote_revision = remote_revision
                    Component.objects.filter(pk=self.pk).update(
                        remote_revision=remote_revision
                    )
                if previous_revision:
                    self.change_set.create(
                        action=ActionEvents.REMOTE_UPDATE,
                        user=user,
                        author=user,
                        details={
                            "branch": self.branch,
                            "previous_remote_revision": previous_revision,
                            "remote_revision": remote_revision,
                        },
                    )
        return True

    def ensure_local_repository(self) -> None:
        """Initialize a local repository before component operations use it."""
        if self.is_repo_link or not self.is_repo_local:
            return
        # Initialization must use the saved component's lock, including the
        # existence check, rather than the standalone repository's path lock.
        with self.repository.lock:
            if os.path.exists(os.path.join(self.full_path, ".git")):
                return

            files = {}
            if self.template:
                content = self.file_format_cls.get_new_file_content(
                    get_encoding_param(self.file_format, self.file_format_params)
                )
                if content is None:
                    raise ValidationError({"template": gettext("File does not exist.")})
                files[self.template] = content
            elif not self.file_format_cls.create_empty_bilingual and not issubclass(
                self.file_format_cls, BilingualUpdateMixin
            ):
                raise ValidationError({"template": gettext("File does not exist.")})

            try:
                LocalRepository.from_files(
                    self.full_path,
                    files,
                    lock=self.repository.lock,
                    create_only=True,
                )
            except LocalRepositoryInitializationConflictError:
                if not LocalRepository.has_initialized_checkout(self.full_path):
                    raise

    def configure_repo(self, validate=False, pull=True) -> None:
        """Ensure repository is correctly set up."""
        if self.is_repo_link:
            return

        if self.is_repo_local:
            self.ensure_local_repository()
            return

        if validate:
            # Model.clean() also runs when a field validator has rejected the
            # submitted URL. Keep that URL out of the existing checkout.
            self.repository.validate_pull_url(self.repo)
            if self.push:
                self.repository.validate_push_url(self.push)

        with self.repository.lock:
            self.repository.configure_remote(
                self.repo, self.push, self.branch, fast=not self.id
            )

            if pull:
                self.update_remote_branch(validate)

    def restore_repo_configuration(self) -> None:
        """Restore the saved remote after a rejected component update."""
        if self.pk is None:
            return
        saved = Component.objects.get(pk=self.pk)
        if saved.is_repo_link or saved.is_repo_local or not saved.repository.is_valid():
            return
        try:
            saved.configure_repo(pull=False)
            saved.configure_branch()
        except RepositoryError:
            report_error(
                "Could not restore repository configuration", project=saved.project
            )

    def configure_branch(self) -> None:
        """Ensure local tracking branch exists and is checked out."""
        if self.is_repo_link:
            return

        with self.repository.lock:
            self.repository.configure_branch(self.branch)

    def uses_changed_files(self, changed) -> bool:
        """Detect whether list of changed files matches configuration."""
        for filename in [self.template, self.intermediate, self.new_base]:
            if filename and filename in changed:
                return True
        try:
            return any(self._match_filemask(path) for path in changed)
        except FileMaskTimeoutError:
            report_error("Component file mask timed out", project=self.project)
            self.log_warning("file mask timed out while checking changed files")
            return True

    def needs_commit_upstream(self) -> bool:
        """
        Detect whether commit is needed because of upstream changes.

        Inspect changed files in the upstream repository to see if any of them
        would trigger parsing of translation files. In case there is none, the
        repository can be merged without committing pending changes.
        """
        changed = self.repository.get_changed_files()
        if self.uses_changed_files(changed):
            return True
        for component in self.linked_children:
            if component.uses_changed_files(changed):
                return True
        return False

    @perform_on_link
    def do_update(self, request: AuthenticatedHttpRequest | None = None, method=None):
        """Perform repository update."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import (
            RepositoryFollowupLockError,
            repository_task_inline_followups,
        )

        user = self.get_update_user(request)
        self.translations_progress = 0
        self.translations_count = 0
        # Hold lock all time here to avoid somebody writing between commit
        # and merge/rebase.
        with self.repository.lock:
            self.store_background_task()
            self.progress_step(0)
            self.configure_repo(pull=False)

            # pull remote
            if not self.update_remote_branch(user=user):
                return False

            self.configure_branch()

            # do we have something to merge?
            try:
                needs_merge = self.repo_needs_merge()
            except RepositoryError:
                # Not yet configured repository
                needs_merge = True

            if not needs_merge and method != "rebase":
                self.delete_alert("MergeFailure")
                self.delete_alert("RepositoryOutdated")
                if not self.needs_branch_update_scan():
                    return True
                result = scan = True
                push = False
            else:
                # Commit possible pending changes before updating the branch.
                committed = False
                if self.needs_commit_upstream():
                    previous_head = self.repository.get_last_revision()
                    self.commit_pending("update", user, skip_push=True)
                    committed = self.repository.get_last_revision() != previous_head
                push = committed or self.effective_push_on_update

                try:
                    result = self.update_branch(
                        request,
                        method=method,
                        skip_push=True,
                        parse_after_update=True,
                        user=user,
                    )
                except RepositoryError:
                    result = scan = False
                else:
                    scan = bool(result)
                    if result is False and self.needs_branch_update_scan():
                        scan = True
                        push = False

        if scan:
            try:
                self.finish_update(request, user, push=push)
            except WeblateLockTimeoutError as error:
                if repository_task_inline_followups.get():
                    raise RepositoryFollowupLockError(
                        error, "pull" if push else "pull-skip-push"
                    ) from error
                raise

        if not self.repo_needs_push():
            RepositoryChanges.clear_if_pushed(self)

        self.progress_step(100)
        self.translations_count = None

        return result

    def needs_branch_update_scan(self) -> bool:
        """Check if the current Git checkout has been imported."""
        if not self.repository.isolates_branch_updates:
            return False
        if self.local_revision != self.repository.last_revision:
            self.store_local_revision()
        if not self.local_revision:
            return False
        if self.processed_revision != self.versioned_revision(self.local_revision):
            return True

        children = self.component_set.only(
            "file_format", "linked_component_id", "local_revision", "processed_revision"
        )
        needs_scan = False
        for child in children.iterator():
            if child.local_revision != self.local_revision:
                self.store_local_revision()
                return True
            needs_scan |= child.processed_revision != child.versioned_revision(
                self.local_revision
            )
        return needs_scan

    def finish_update(
        self,
        request: AuthenticatedHttpRequest | None,
        user: User,
        *,
        push: bool = True,
    ) -> None:
        """
        Parse and push a repository after a successful pull.

        ``push`` is decided by :meth:`do_update`. A scan catching up with an
        already-published update skips the push.
        """
        parse_error = None
        try:
            self.create_translations(request=request, user=user)
        except FileParseError as error:
            parse_error = error

        if push:
            self.push_if_needed(do_update=False)
        else:
            self.log_info("skipped automatic push after update")
        if parse_error is not None:
            raise parse_error

    def get_update_user(self, request: AuthenticatedHttpRequest | None) -> User:
        """Return user to credit for background update events."""
        user = request.user if request else get_acting_user()
        if user is not None:
            return user

        return InternalBot.UPDATE.get_user()

    @perform_on_link
    def push_if_needed(self, do_update=True) -> None:
        """
        Push changes to upstream if needed.

        Checks for:

        * Pushing on commit
        * Configured push
        * Whether there is something to push
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import (
            repository_task_deferred_auto_push,
            repository_task_inline_followups,
            repository_task_suppress_auto_push,
        )

        if repository_task_suppress_auto_push.get():
            self.log_info("skipped push: handled by repository operation")
            return
        if (deferred := repository_task_deferred_auto_push.get()) is not None:
            deferred[self.pk] = lambda: self.push_if_needed(do_update=do_update)
            self.log_info("deferred push: repository operation in progress")
            return
        if not self.effective_push_on_commit:
            self.log_info("skipped push: push on commit disabled")
            return
        if not self.can_push():
            self.log_info("skipped push: upstream not configured")
            return
        if not self.repo_needs_push():
            self.log_info(
                "skipped push: nothing to push (%d/%d outgoing)",
                self.count_repo_outgoing,
                self.count_push_branch_outgoing,
            )
            return
        if settings.CELERY_TASK_ALWAYS_EAGER or repository_task_inline_followups.get():
            self.do_push(None, force_commit=False, do_update=do_update)
        else:
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.tasks import perform_push

            self.log_info("scheduling push")
            self.queue_background_task(
                perform_push, self.pk, None, force_commit=False, do_update=do_update
            )

    def get_push_user(self, request: AuthenticatedHttpRequest | None) -> User:
        """Return user to credit for push events."""
        user = request.user if request else get_acting_user()
        if user is not None:
            return user

        return InternalBot.PUSH.get_user()

    @perform_on_link
    def push_repo(
        self,
        request: AuthenticatedHttpRequest | None,
        user: User,
        retry: bool = True,
    ):
        """Push repository changes upstream."""
        with self.repository.lock:
            self.log_info("pushing to remote repo")
            try:
                pull_request_url = self.repository.push(self.push_branch)
            except RepositoryError as error:
                redirect_field = (
                    "push"
                    if isinstance(error, RepositoryRedirectError)
                    and self.push == error.original_url
                    else "repo"
                )
                if (
                    retry
                    and isinstance(error, RepositoryRedirectError)
                    and self.persist_repository_redirect(redirect_field, error)
                ):
                    return self.push_repo(request, user, retry=False)
                error_text = self.error_text(error)
                report_error(
                    "Could not push the repo",
                    project=self.project,
                    skip_error_reporting=not settings.DEBUG
                    or isinstance(error, RepositoryTemplateError),
                )
                self.change_set.create(
                    action=ActionEvents.FAILED_PUSH,
                    target=error_text,
                    user=user,
                )
                if retry:
                    if should_auto_add_ssh_host_key(error_text):
                        # Try adding SSH key and retry
                        self.add_ssh_host_key()
                        return self.push_repo(request, user, retry=False)
                    if "fetch first" in error_text:
                        # Upstream has moved, try additional update via calling do_push
                        return self.do_push(request, retry=False)
                    if (
                        "shallow update not allowed" in error_text
                        or "expected old/new/ref, got 'shallow" in error_text
                    ):
                        try:
                            self.repository.unshallow()
                        except RepositoryError:
                            report_error(
                                "Could not unshallow the repo",
                                project=self.project,
                                skip_error_reporting=not settings.DEBUG,
                            )
                        else:
                            return self.push_repo(request, user, retry=False)
                messages.error(
                    request,
                    gettext("Could not push %(component)s: %(error_text)s")
                    % {
                        "component": self,
                        "error_text": error_text,
                    },
                )
                self.add_alert(
                    "PushFailure", **self.get_repository_alert_details(error)
                )
                return False
            RepositoryChanges.clear_if_pushed(self)
            self.delete_alert("PushFailure")
            if pull_request_url:
                try:
                    URLValidator(schemes=["http", "https"])(pull_request_url)
                except ValidationError:
                    pull_request_url = None
            if pull_request_url and pull_request_url != self.pull_request_url:
                self.pull_request_url = pull_request_url
                Component.objects.filter(pk=self.pk).update(
                    pull_request_url=pull_request_url
                )
            return True

    @property
    def pushes_to_different_location(self) -> bool:
        return (
            self.branch != self.push_branch
            or self.repository.pushes_to_different_location
        )

    @perform_on_link
    def do_push(
        self,
        request,
        force_commit: bool = True,
        do_update: bool = True,
        retry: bool = True,
    ) -> bool:
        """Push changes to remote repo."""
        # Skip push for local only repo
        if self.is_repo_local:
            return True

        # Do we have push configured
        if not self.can_push():
            messages.error(request, gettext("Push is turned off for %s.") % self)
            return False

        # Commit any pending changes
        if force_commit:
            self.commit_pending(
                "push", request.user if request else None, skip_push=True
            )

        # Do we have anything to push?
        if not self.repo_needs_push():
            return True

        if do_update:
            # Update the repo
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.repository_context import suppress_repository_auto_push

            try:
                with suppress_repository_auto_push():
                    self.do_update(request)
            except FileParseError:
                self.push_if_needed(do_update=False)
                raise

            # Were all changes merged?
            if not self.pushes_to_different_location and self.repo_needs_merge():
                return False

        # Prefetch addons for linked children to avoid N+1 queries
        linked_children_list = list(self.linked_children)
        if linked_children_list:
            # ruff: ignore[import-outside-top-level]
            from weblate.addons.models import Addon

            Addon.objects.prefetch_for_components(linked_children_list)

        # Send pre push signal
        vcs_pre_push.send(sender=self.__class__, component=self)
        for component in linked_children_list:
            vcs_pre_push.send(sender=component.__class__, component=component)

        user = self.get_push_user(request)

        # Do actual push
        with acting_user_context(user):
            result = self.push_repo(request, user, retry=retry)
        if not result:
            return False

        self.change_set.create(
            action=ActionEvents.PUSH,
            user=user,
        )

        vcs_post_push.send(sender=self.__class__, component=self)
        for component in linked_children_list:
            vcs_post_push.send(sender=component.__class__, component=component)

        return True

    @transaction.atomic
    def reset_repository_to_remote(
        self,
        request: AuthenticatedHttpRequest | None,
        user: User | None,
        *,
        keep_changes: bool,
    ) -> str | None:
        with self.track_local_head_change() as head_change:
            repo_unit_filter = Q(translation__component=self) | Q(
                translation__component__linked_component=self
            )
            previous_head = head_change.previous_head or "N/A"
            # First check we're up to date
            self.update_remote_branch(user=user)

            if keep_changes:
                # Mark all strings as pending when keeping changes
                self.do_file_sync(request, do_commit=False, store_disk_state=False)
            else:
                # Explicitly remove all pending changes
                PendingUnitChange.objects.filter(
                    Q(unit__translation__component=self)
                    | Q(unit__translation__component__linked_component=self)
                ).delete()
            # Remove disk state as we are going to change that
            Unit.objects.filter(repo_unit_filter).clear_disk_state()

            # Do actual reset
            self.log_info("resetting to remote repo")
            self.repository.reset()
            new_head = head_change.refresh_new_head()

            self.change_set.create(
                action=ActionEvents.RESET,
                user=user,
                details={
                    "new_head": new_head,
                    "previous_head": previous_head,
                },
            )
            self.delete_alert("MergeFailure")
            self.delete_alert("RepositoryOutdated")
            self.delete_alert("PushFailure")
            self.delete_alert("RepositoryOperationFailure")

            if keep_changes and not self.restore_pending_translation_files(
                request=request, user=user
            ):
                return None

            RepositoryChanges.clear(self)

            if not keep_changes:
                self.trigger_post_update(
                    previous_head=previous_head,
                    skip_push=False,
                    user=user,
                    parse_after_update=True,
                )

                # create translation objects for all files
                self.create_translations(request=request, force=True)

            return previous_head

    @perform_on_link
    def do_reset(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        keep_changes: bool = False,
    ) -> bool:
        """Reset repo to match remote."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.recovery import reset_with_recovery

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import (
            RepositoryFollowupLockError,
            repository_task_inline_followups,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import perform_commit, perform_component_commit

        user = request.user if request else get_acting_user()
        try:
            previous_head = reset_with_recovery(
                self, request, user, keep_changes=keep_changes
            )
        except (RepositoryError, OSError) as error:
            report_error(
                "Could not reset the repository",
                project=self.project,
                skip_error_reporting=not settings.DEBUG,
            )
            messages.error(
                request,
                gettext("Could not reset to remote branch on %(component)s: %(error)s")
                % {
                    "component": self,
                    "error": self.error_text(
                        error
                        if isinstance(error, RepositoryError)
                        else RepositoryError(1, str(error))
                    ),
                },
            )
            return False

        if previous_head is None:
            return False

        if keep_changes:
            if repository_task_inline_followups.get():
                try:
                    perform_component_commit(
                        self,
                        "reset-sync",
                        user,
                        force_scan=True,
                        previous_head=previous_head,
                    )
                except WeblateLockTimeoutError as error:
                    raise RepositoryFollowupLockError(
                        error,
                        "reset-keep",
                        previous_head=previous_head,
                    ) from error
            else:
                # Trigger commit and scan in the background
                self.queue_background_task(
                    perform_commit,
                    self.pk,
                    "reset-sync",
                    user_id=request.user.id if request else None,
                    force_scan=True,
                    previous_head=previous_head,
                )
        return True

    def get_pending_translation_restore_rollback_revision(
        self, *, reset_repository_on_failure: bool
    ) -> str | None:
        if reset_repository_on_failure:
            return None
        try:
            return self.repository.last_revision
        except RepositoryError:
            return None

    def cleanup_pending_translation_restore_files(
        self, missing_translations: list[Translation]
    ) -> None:
        for translation in missing_translations:
            with suppress(OSError, ValidationError):
                fullname = translation.get_filename()
                if fullname is not None:
                    os.unlink(fullname)

    def restore_pending_translation_files(
        self,
        *,
        request: AuthenticatedHttpRequest | None = None,
        user: User | None = None,
        apply_pending_filters: bool = False,
        reset_repository_on_failure: bool = True,
    ) -> bool:
        """Recreate missing translation files before reapplying pending changes."""
        missing_translations: list[Translation] = []
        failures: list[tuple[Translation, str]] = []
        checked_components: dict[int, tuple[bool, str | None]] = {}

        translations = Translation.objects.filter(
            pk__in=PendingUnitChange.objects.for_component(
                self,
                apply_filters=apply_pending_filters,
                include_linked=True,
            )
            .values_list("unit__translation_id", flat=True)
            .distinct()
        ).select_related("component", "language")

        with self.repository.lock:
            for translation in sorted(
                translations, key=lambda item: not item.is_source
            ):
                translation = self.reuse_component_for_translation(
                    translation, reuse_source=True
                )
                if not translation.filename:
                    continue

                try:
                    fullname = translation.get_filename()
                except ValidationError as error:
                    failures.append((translation, "; ".join(error.messages)))
                    continue

                if fullname is None or os.path.exists(fullname):
                    continue

                component = translation.component
                if component.pk not in checked_components:
                    component.drop_template_store_cache()
                    try:
                        checked_components[component.pk] = (
                            component.can_restore_missing_translation_file(),
                            component.new_lang_error_message,
                        )
                    except ValidationError as error:
                        checked_components[component.pk] = (
                            False,
                            "; ".join(error.messages),
                        )

                can_restore, error_message = checked_components[component.pk]
                if not can_restore:
                    failures.append((translation, cast("str", error_message)))
                    continue

                missing_translations.append(translation)

            if failures:
                operation_log = (
                    "reset/reapply" if reset_repository_on_failure else "file sync"
                )
                for translation, reason in failures:
                    translation.component.log_warning(
                        "%s can not restore missing translation file %s: %s",
                        operation_log,
                        translation.filename,
                        reason,
                        sensitive=True,
                        public_message=f"Could not restore translation file {translation.filename}.",
                    )

                if request is not None:
                    filenames = ", ".join(
                        sorted(
                            {translation.filename for translation, _reason in failures}
                        )
                    )
                    if reset_repository_on_failure:
                        messages.error(
                            request,
                            ngettext(
                                "Reset the repository, but could not reapply pending translations because %(files)s is missing. Pending changes were kept. To recover, add the file upstream and rescan, or configure the component so Weblate can create the translation file.",
                                "Reset the repository, but could not reapply pending translations because these files are missing: %(files)s. Pending changes were kept. To recover, add the files upstream and rescan, or configure the component so Weblate can create the translation files.",
                                len(failures),
                            )
                            % {"files": filenames},
                        )
                    else:
                        messages.error(
                            request,
                            ngettext(
                                "File synchronization could not recreate %(files)s because it is missing. Pending changes were kept. To recover, add the file upstream and rescan, or configure the component so Weblate can create the translation file.",
                                "File synchronization could not recreate these files because they are missing: %(files)s. Pending changes were kept. To recover, add the files upstream and rescan, or configure the component so Weblate can create the translation files.",
                                len(failures),
                            )
                            % {"files": filenames},
                        )
                return False

            if not missing_translations:
                return True

            current_translation: Translation | None = None
            restored_components: dict[int, Component] = {}
            rollback_revision = self.get_pending_translation_restore_rollback_revision(
                reset_repository_on_failure=reset_repository_on_failure
            )
            try:
                with transaction.atomic():
                    for translation in missing_translations:
                        current_translation = translation
                        translation.component.restore_missing_translation_file(
                            translation,
                            user=user,
                            skip_push=True,
                            signals=False,
                        )
                        restored_components[translation.component.pk] = (
                            translation.component
                        )
            except Exception as error:
                return self.handle_restore_pending_translation_failure(
                    request=request,
                    missing_translations=missing_translations,
                    current_translation=current_translation,
                    error=error,
                    reset_repository_on_failure=reset_repository_on_failure,
                    rollback_revision=rollback_revision,
                )

            for component in restored_components.values():
                component.send_post_commit_signal(store_hash=False)

            return True

    def rollback_file_sync_pending_translation_restore(
        self,
        *,
        missing_translations: list[Translation],
        rollback_revision: str,
    ) -> None:
        with self.repository.lock:
            self.repository.clean_revision_cache()
            if self.repository.last_revision != rollback_revision:
                self.repository.reset_to_revision(rollback_revision)
            self.cleanup_pending_translation_restore_files(missing_translations)
            self.repository.cleanup_files()
        if self.id:
            self.store_local_revision()

    def handle_restore_pending_translation_failure(
        self,
        *,
        request: AuthenticatedHttpRequest | None,
        missing_translations: list[Translation],
        current_translation: Translation | None,
        error: Exception,
        reset_repository_on_failure: bool = True,
        rollback_revision: str | None = None,
    ) -> bool:
        failed_component = (
            current_translation.component if current_translation is not None else self
        )
        error_message = failed_component.get_parse_error_message(error)
        operation_log = "reset/reapply" if reset_repository_on_failure else "file sync"
        operation_report = "reset" if reset_repository_on_failure else "file sync"
        report_error(
            f"Could not recreate missing translation file during {operation_report}",
            project=failed_component.project,
            exception=error,
        )
        if current_translation is not None:
            failed_component.log_error(
                "%s failed to recreate %s: %s",
                operation_log,
                current_translation.filename,
                error_message,
                sensitive=True,
                public_message=f"Could not restore translation file {current_translation.filename}.",
            )
        else:
            failed_component.log_error(
                "%s failed before recreating missing translation files: %s",
                operation_log,
                error_message,
                sensitive=True,
                public_message="Could not restore missing translation files.",
            )
        if reset_repository_on_failure:
            try:
                with self.repository.lock:
                    self.repository.reset()
                    self.repository.cleanup_files()
            except RepositoryError:
                report_error(
                    "Could not roll back partial translation file restore during reset",
                    project=self.project,
                    skip_error_reporting=not settings.DEBUG,
                )
                self.log_error(
                    "reset/reapply failed to roll back partial missing translation restore",
                    sensitive=False,
                )
        elif rollback_revision is not None:
            try:
                self.rollback_file_sync_pending_translation_restore(
                    missing_translations=missing_translations,
                    rollback_revision=rollback_revision,
                )
            except RepositoryError:
                report_error(
                    "Could not roll back partial translation file restore during file sync",
                    project=self.project,
                    skip_error_reporting=not settings.DEBUG,
                )
                self.log_error(
                    "file sync failed to roll back partial missing translation restore",
                    sensitive=False,
                )
        if request is not None:
            if current_translation is not None:
                if reset_repository_on_failure:
                    messages.error(
                        request,
                        gettext(
                            "Reset the repository, but could not recreate %(file)s while reapplying pending translations. Pending changes were kept."
                        )
                        % {"file": current_translation.filename},
                    )
                else:
                    messages.error(
                        request,
                        gettext(
                            "File synchronization could not recreate %(file)s before committing pending translations. Pending changes were kept."
                        )
                        % {"file": current_translation.filename},
                    )
            else:
                filenames = ", ".join(
                    sorted(
                        {
                            translation.filename
                            for translation in missing_translations
                            if translation.filename
                        }
                    )
                )
                if filenames:
                    if reset_repository_on_failure:
                        messages.error(
                            request,
                            ngettext(
                                "Reset the repository, but could not recreate %(files)s while reapplying pending translations. Pending changes were kept.",
                                "Reset the repository, but could not recreate these files while reapplying pending translations: %(files)s. Pending changes were kept.",
                                len(missing_translations),
                            )
                            % {"files": filenames},
                        )
                    else:
                        messages.error(
                            request,
                            ngettext(
                                "File synchronization could not recreate %(files)s before committing pending translations. Pending changes were kept.",
                                "File synchronization could not recreate these files before committing pending translations: %(files)s. Pending changes were kept.",
                                len(missing_translations),
                            )
                            % {"files": filenames},
                        )
                elif reset_repository_on_failure:
                    messages.error(
                        request,
                        gettext(
                            "Reset the repository, but could not recreate pending translations. Pending changes were kept."
                        ),
                    )
                else:
                    messages.error(
                        request,
                        gettext(
                            "File synchronization could not recreate pending translations. Pending changes were kept."
                        ),
                    )
        return False

    @perform_on_link
    def do_cleanup(self, request: AuthenticatedHttpRequest | None = None) -> bool:
        """Clean up the repository."""
        self.log_info("cleaning up the repo")
        try:
            with self.track_local_head_change():
                self.repository.cleanup()
        except RepositoryError:
            report_error(
                "Could not clean the repository",
                project=self.project,
                skip_error_reporting=not settings.DEBUG,
            )
            messages.error(
                request,
                gettext("Could not clean the repository on %s.") % self,
            )
            return False

        self.change_set.create(
            action=ActionEvents.REPO_CLEANUP,
            user=get_acting_user()
            or (request.user if request else None)
            or self.get_repository_maintenance_user(),
        )

        return True

    @perform_on_link
    @transaction.atomic
    def do_file_sync(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        do_commit: bool = True,
        store_disk_state: bool = True,
    ) -> bool:
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import get_anonymous

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import (
            RepositoryFollowupLockError,
            repository_task_inline_followups,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import perform_commit, perform_component_commit

        pending: list[PendingUnitChange] = []
        units_to_update: list[Unit] = []
        anonymous_id = get_anonymous().id
        actor_id = self.get_update_user(request).pk
        # Local repositories have no upstream source of truth. Reapply can use
        # the same unit-creation path as adding strings in Weblate.
        components = [self, *self.linked_children]
        local_components = {
            component.pk
            for component in components
            if component.effective_repo_component.is_repo_local
            and component.file_format_cls.can_add_unit
        }
        local_plural_components = {
            component.pk
            for component in components
            if component.pk in local_components
            and component.file_format_cls.supports_adding_plural_units()
        }
        local_templates = {
            component.pk
            for component in components
            if component.pk in local_components and component.has_template()
        }
        # django-stubs cannot track annotations returned by queryset helpers.
        units = (
            Unit.objects.filter(  # type: ignore[misc]
                Q(translation__component=self)
                | Q(translation__component__linked_component=self)
            )
            .exclude(
                Q(
                    translation__language_id=F(
                        "translation__component__source_language_id"
                    )
                )
                & ~Q(translation__component_id__in=local_templates)
                | Q(translation__filename="")
            )
            .with_last_content_author()
            .values(
                "id",
                "translation__component_id",
                "target",
                "source",
                "explanation",
                "state",
                "details",
                "automatically_translated",
                "source_unit__explanation",
                "last_content_author_id",
            )
        )
        for unit in units.iterator(chunk_size=1000):
            if store_disk_state:
                details = unit["details"] or {}
                if "disk_state" not in details:
                    details = {
                        **details,
                        "disk_state": Unit.get_disk_state(
                            target=unit["target"],
                            state=unit["state"],
                            explanation=unit["explanation"],
                            automatically_translated=unit["automatically_translated"],
                        ),
                    }
                    # Mark the selected row as existing, leaving other fields deferred.
                    units_to_update.append(
                        Unit.from_db(units.db, ["id", "details"], [unit["id"], details])
                    )
                    if len(units_to_update) == 500:
                        Unit.objects.using(units.db)._bulk_update_values(  # ruff: ignore[private-member-access]
                            units_to_update, ("details",)
                        )
                        units_to_update.clear()

            pending.append(
                PendingUnitChange.build_unit_change(
                    unit_id=unit["id"],
                    author_id=unit["last_content_author_id"] or anonymous_id,
                    user_id=actor_id,
                    target=unit["target"],
                    explanation=unit["explanation"],
                    state=unit["state"],
                    add_unit=unit["translation__component_id"] in local_components
                    and (
                        unit["translation__component_id"] in local_plural_components
                        or (
                            not is_plural(unit["source"])
                            and not is_plural(unit["target"])
                        )
                    ),
                    source_unit_explanation=unit["source_unit__explanation"] or "",
                    automatically_translated=unit["automatically_translated"],
                )
            )
            if len(pending) > 1000:
                PendingUnitChange.objects.bulk_create(pending)
                pending.clear()

        if units_to_update:
            Unit.objects.using(units.db)._bulk_update_values(  # ruff: ignore[private-member-access]
                units_to_update, ("details",)
            )
            units_to_update.clear()

        if pending:
            PendingUnitChange.objects.bulk_create(pending)
            pending.clear()

        self.change_set.create(
            action=ActionEvents.FORCE_SYNC,
            user=get_acting_user() or self.get_update_user(request),
        )

        if do_commit:
            if not self.restore_pending_translation_files(
                request=request,
                user=request.user if request else get_acting_user(),
                apply_pending_filters=True,
                reset_repository_on_failure=False,
            ):
                return False
            if repository_task_inline_followups.get():
                user = request.user if request else get_acting_user()

                @capture_change_origin
                def commit_file_sync() -> None:
                    try:
                        perform_component_commit(self, "file-sync", user)
                    except WeblateLockTimeoutError as error:
                        raise RepositoryFollowupLockError(error, "file-sync") from error

                transaction.on_commit(commit_file_sync)
            else:
                self.queue_background_task(
                    perform_commit,
                    self.pk,
                    "file-sync",
                    user_id=request.user.id if request else None,
                )

        return True

    @perform_on_link
    @transaction.atomic
    def do_file_scan(self, request: AuthenticatedHttpRequest | None = None) -> bool:
        self.commit_pending("file-scan", request.user if request else None)
        self.change_set.create(
            action=ActionEvents.FORCE_SCAN,
            user=get_acting_user() or self.get_update_user(request),
        )

        self.create_translations(request=request, force=True)
        return True

    def get_repo_link_url(self) -> str:
        return f"weblate://{'/'.join(self.get_url_path())}"

    @cached_property
    def linked_children(self) -> ComponentQuerySet:
        """Return list of components which links repository to us."""
        if self.is_repo_link:
            return self.component_set.none()
        children = self.component_set.prefetch()
        for child in children:
            child.linked_component = self
        return children

    def get_linked_children_for_template(self):
        return [
            {
                "project_name": linked.project.name,
                "full_name": str(linked),
                "name": linked.name,
                "url": get_site_url(linked.get_absolute_url()),
            }
            for linked in self.linked_children
        ]

    def reuse_component_for_translation(
        self, translation: Translation, *, reuse_source: bool = False
    ) -> Translation:
        if translation.component_id == self.id:
            translation.component = self
        if translation.component.linked_component_id == self.id:
            translation.component.linked_component = self
        if (
            reuse_source
            and translation.pk == translation.component.source_translation.pk
        ):
            translation = translation.component.source_translation
        return translation

    @staticmethod
    def preload_commit_workflows(translations: list[Translation]) -> None:
        from weblate.trans.models.project import (  # ruff: ignore[import-outside-top-level]
            CommitPolicyChoices,
        )

        by_project: dict[int, list[Translation]] = defaultdict(list)
        for translation in translations:
            by_project[translation.component.project_id].append(translation)

        for project_translations in by_project.values():
            project = project_translations[0].component.project
            if project.commit_policy != CommitPolicyChoices.APPROVED_ONLY:
                continue
            languages = {
                translation.language_id: project.project_languages[translation.language]
                for translation in project_translations
            }
            project.project_languages.preload_workflow_settings(languages.values())
            for translation in project_translations:
                translation.__dict__["workflow_settings"] = languages[
                    translation.language_id
                ].workflow_settings

    @perform_on_link
    def commit_pending(
        self, reason: str, user: User | None, skip_push: bool = False
    ) -> bool:
        """Check whether there is any translation to be committed."""
        pending_translation_ids = PendingUnitChange.objects.for_component(
            self, apply_filters=True, include_linked=True
        ).values_list("unit__translation_id", flat=True)

        # Get all translations with committable changes, source translation first.
        translations = sorted(
            Translation.objects.filter(pk__in=pending_translation_ids)
            .distinct()
            .prefetch_related("component__project", "language"),
            key=lambda translation: not translation.is_source,
        )
        components = {}
        skipped = set()
        source_updated_components = []
        translation_pks = defaultdict(list)
        was_changed: bool = False

        if not translations:
            return True

        if user is None:
            user = InternalBot.COMMIT.get_user()

        translations = [
            self.reuse_component_for_translation(translation, reuse_source=True)
            for translation in translations
        ]
        # Populate the actual instances used below, including reused source translations.
        # Per-translation policy checks can then use enable_review without querying
        # workflow settings once for every language.
        self.preload_commit_workflows(translations)

        # Commit pending changes
        with self.track_local_head_change():
            for translation in translations:
                component = translation.component
                if component.pk in skipped:
                    # We already failed at this component
                    continue
                if component.pk not in components:
                    # Validate template is valid
                    if component.has_template():
                        try:
                            component.template_store  # ruff: ignore[useless-expression]
                        except FileParseError as error:
                            if not is_expected_parse_error(error):
                                report_error(
                                    "Could not parse template file on commit",
                                    project=self.project,
                                )
                            component.log_error(
                                "skipping commit due to error: %s", error
                            )
                            component.update_import_alerts(delete=False)
                            skipped.add(component.pk)
                            continue

                    components[component.pk] = component
                with self.start_tracing_span("commit_pending"):
                    translation_changed = translation._commit_pending(  # ruff: ignore[private-member-access]
                        reason, user
                    )
                was_changed |= translation_changed
                if translation_changed and component.has_template():
                    translation_pks[component.pk].append(translation.pk)
                    if translation.is_source:
                        source_updated_components.append(component)

            # Update hash of other translations, otherwise they would be seen as having change
            for component in source_updated_components:
                for translation in component.translation_set.exclude(
                    pk__in=translation_pks[component.pk]
                ):
                    translation.store_hash()

        if was_changed:
            # Fire postponed post commit signals
            for component in components.values():
                component.send_post_commit_signal()
                component.update_import_alerts(delete=False)

            # Push if enabled
            if not skip_push:
                self.push_if_needed()

        return True

    def commit_files(
        self,
        *,
        template: str | None = None,
        author: str | None = None,
        author_identity: tuple[str, str] | None = None,
        timestamp: datetime | None = None,
        files: list[str] | None = None,
        signals: bool = True,
        skip_push: bool = False,
        extra_context: dict[str, Any] | None = None,
        message: str | None = None,
        component: models.Model | None = None,
        store_hash: bool = True,
    ):
        """Commit files to the repository."""
        linked = self.linked_component
        if linked:
            return linked.commit_files(
                template=template,
                author=author,
                author_identity=author_identity,
                timestamp=timestamp,
                files=files,
                signals=signals,
                skip_push=skip_push,
                extra_context=extra_context,
                message=message,
                component=self,
                store_hash=store_hash,
            )

        with self.start_tracing_span("commit_files"), self.track_local_head_change():
            if message is None:
                if template is None:
                    msg = "Missing template when message is not specified"
                    raise ValueError(msg)
                # Handle context
                context = {"component": component or self, "author": author}
                if extra_context:
                    context.update(extra_context)

                # Generate commit message
                message = render_repository_template(
                    template, setting="commit message", **context
                )

            # Actual commit
            if author_identity is not None:
                committed = cast("GitRepository", self.repository).commit(
                    message,
                    author,
                    localtime(timestamp),
                    files,
                    author_identity=author_identity,
                )
            else:
                committed = self.repository.commit(
                    message, author, localtime(timestamp), files
                )
            if not committed:
                return False

            # Send post commit signal
            if signals:
                self.send_post_commit_signal(store_hash=store_hash)

            # Push if we should
            if not skip_push:
                self.push_if_needed()

            return True

    def send_post_commit_signal(self, store_hash: bool = True) -> None:
        vcs_post_commit.send(
            sender=self.__class__, component=self, store_hash=store_hash
        )

    def get_parse_error_message(self, error) -> str:
        error_message = getattr(error, "strerror", "")
        if not error_message:
            error_message = getattr(error, "message", "")
        if not error_message:
            error_message = str(error)
        return sanitize_backend_error_message(
            error_message,
            repo_urls=(self.repo, self.push),
            extra_paths=(self.full_path,),
        )

    def handle_parse_error(
        self, error, translation=None, filename=None, reraise: bool = True
    ) -> None:
        """Process parse errors."""
        error_message = self.get_parse_error_message(error)
        if filename is None:
            filename = self.template if translation is None else translation.filename
        self.trigger_alert("ParseError", error=error_message, filename=filename)
        if self.id:
            self.change_set.create(
                translation=translation,
                action=ActionEvents.PARSE_ERROR,
                details={"error_message": error_message, "filename": filename},
                user=self.get_update_user(None),
            )
        if reraise:
            raise FileParseError(error_message) from error

    @perform_on_link
    def store_local_revision(self) -> None:
        """Store current revision in the database."""
        self.local_revision = self.repository.last_revision
        # Avoid using save as that does complex things and we
        # just want to update the database
        with transaction.atomic():
            queryset = Component.objects.filter(
                Q(pk=self.pk) | Q(linked_component=self)
            )
            # Lock rows in a stable order and exhaust the queryset without
            # materializing all PKs in memory.
            for _ in (
                queryset.order_by("pk")
                .select_for_update()
                .values_list("pk", flat=True)
                .iterator()
            ):
                pass
            queryset.update(local_revision=self.local_revision)

    def try_get_local_head_revision(self) -> str | None:
        try:
            return self.repository.last_revision
        except RepositoryError:
            return None

    def get_local_head_revision(self) -> str:
        return self.repository.last_revision

    def handle_repository_recovery(
        self, recovery_events: list[RepositoryRecoveryEvent]
    ) -> None:
        """Record automatic recovery from interrupted repository operations."""
        if self._state.adding:
            return
        for event in recovery_events:
            self.change_set.create(
                action=ActionEvents.REPO_CLEANUP,
                user=self.get_repository_maintenance_user(),
                details={
                    "recovery": True,
                    "operation": event.operation,
                    **event.details,
                },
            )
        self.delete_alert("RepositoryOperationFailure")

    def handle_automerge_failure(self, error: str | RepositoryStructuredError) -> None:
        """
        Surface a failed automatic merge of a pull request.

        The push itself succeeded, so this only raises an alert instead of
        reporting a repository error.
        """
        if self._state.adding:
            return
        self.add_alert("AutomergeFailure", error=error)

    def handle_automerge_success(self) -> None:
        """Clear a previously reported automatic merge failure."""
        if self._state.adding:
            return
        self.delete_alert("AutomergeFailure")

    def handle_pull_request_update_failure(
        self, error: str | RepositoryStructuredError
    ) -> None:
        """Surface a failed pull request customization."""
        if self._state.adding:
            return
        self.add_alert("PullRequestUpdateFailure", error=error)

    def handle_pull_request_update_success(self) -> None:
        """Clear a pull request customization failure."""
        if self._state.adding:
            return
        self.delete_alert("PullRequestUpdateFailure")

    def handle_repository_recovery_failure(self, error: Exception) -> None:
        """Surface failed recovery from interrupted repository operations."""
        if self._state.adding:
            return
        details: RepositoryAlertDetails
        if isinstance(error, RepositoryError):
            details = self.get_repository_alert_details(error)
        else:
            details = {"error": str(error), "diagnoses": []}
        self.add_alert("RepositoryOperationFailure", **details)

    @perform_on_link
    @contextmanager
    def track_local_head_change(self) -> Generator[LocalHeadChange]:
        """Track local HEAD changes and persist them on exit."""
        head_change = LocalHeadChange(component=self)
        with self.repository.lock:
            head_change.previous_head = self.try_get_local_head_revision()
            raised = False
            try:
                yield head_change
            except BaseException:
                raised = True
                raise
            finally:
                try:
                    if head_change.new_head is None:
                        head_change.refresh_new_head()
                    if self.id and head_change.needs_local_revision_sync:
                        self.store_local_revision()
                except Exception:
                    if not raised:
                        raise

    def get_branch_update_kwargs(self, method: str) -> dict[str, Any]:
        if method == "rebase":
            return {}
        kwargs: dict[str, Any] = {
            "message": render_repository_template(
                self.effective_merge_message, setting="merge message", component=self
            )
        }
        if method == "merge_noff":
            kwargs["no_ff"] = True
        return kwargs

    def record_failed_branch_update(
        self,
        action: ActionEvents,
        error: RepositoryError,
        previous_head: str,
        user: User,
    ) -> None:
        if not self.pk:
            return
        if isinstance(error, RepositoryWorktreeError):
            status, status_error = (
                sanitize_backend_error_message(
                    text,
                    repo_urls=(self.repo, self.push),
                    extra_paths=(self.full_path,),
                    url_placeholder="...",
                )
                for text in (error.status, error.status_error)
            )
        else:
            try:
                status = self.repository.status()
                status_error = ""
            except RepositoryError as status_exception:
                status = ""
                status_error = self.error_text(status_exception, localize=False)
        error_text = self.error_text(error, localize=False)
        details = {
            "error": error_text,
            "previous_head": previous_head,
            "status": status,
        }
        if status_error:
            details["status_error"] = status_error
        self.change_set.create(
            action=action, target=error_text, user=user, author=user, details=details
        )
        alert = self.get_repository_alert_details(error)
        if (
            status
            and isinstance(error, RepositoryWorktreeError)
            and isinstance(alert["error"], str)
        ):
            alert["error"] += "\n\n" + status
        if isinstance(error, RepositoryWorktreeError) and error.conflicts is not None:
            alert["conflicts"] = {
                "paths": [
                    sanitize_backend_error_message(
                        path,
                        repo_urls=(self.repo, self.push),
                        extra_paths=(self.full_path,),
                        url_placeholder="...",
                        normalize_whitespace=False,
                    )
                    for path in error.conflicts["paths"]
                ],
                "total": error.conflicts["total"],
            }
        self.add_alert("MergeFailure", **alert)

    def versioned_revision(self, revision: str) -> str:
        if version := self.file_format_cls.parse_version:
            return f"{revision}:{version}"
        return revision

    @perform_on_link
    def update_branch(
        self,
        request: AuthenticatedHttpRequest | None = None,
        method: str | None = None,
        skip_push: bool = False,
        parse_after_update: bool = False,
        user: User | None = None,
        raise_update_errors: bool = True,
    ) -> bool | None:
        """Update current branch to match remote (if possible)."""
        if method is None:
            method = self.merge_style
        if user is None:
            user = self.get_update_user(request)
        # run pre update hook
        vcs_pre_update.send(sender=self.__class__, component=self)
        for component in self.linked_children:
            vcs_pre_update.send(sender=component.__class__, component=component)

        # Apply logic for merge or rebase
        if method == "rebase":
            method_func = self.repository.rebase
            error_msg = gettext("Could not rebase local branch onto remote branch %s.")
            action = ActionEvents.REBASE
            action_failed = ActionEvents.FAILED_REBASE
        else:
            method_func = self.repository.merge
            error_msg = gettext("Could not merge remote branch into %s.")
            action = ActionEvents.MERGE
            action_failed = ActionEvents.FAILED_MERGE

        with self.track_local_head_change() as head_change:
            previous_head = head_change.previous_head or "N/A"
            repository = self.repository
            try:
                kwargs = self.get_branch_update_kwargs(method)
                # Try to merge it
                method_func(**kwargs)
                new_head = head_change.refresh_new_head()
                self.log_info(
                    "%s remote into repo %s..%s",
                    method,
                    previous_head,
                    new_head or "N/A",
                )
            except RepositoryError as error:
                # Report error
                if not error.reported:
                    report_error(
                        f"Failed {method}",
                        project=self.project,
                        skip_error_reporting=not settings.DEBUG
                        or isinstance(error, RepositoryTemplateError),
                    )

                self.record_failed_branch_update(
                    action_failed, error, previous_head, user
                )

                # Reset repo back
                if not repository.isolates_branch_updates and not isinstance(
                    error, RepositoryTemplateError
                ):
                    method_func(abort=True)

                # Tell user (if there is any)
                messages.error(request, error_msg % self)

                if raise_update_errors:
                    raise
                return None

            # Delete alerts
            if self.id:
                self.delete_alert("MergeFailure")
                self.delete_alert("RepositoryOutdated")
                if not self.repo_needs_push():
                    self.delete_alert("PushFailure")

            # Some backends can update the working tree without moving HEAD, so
            # the stored local revision remains the authoritative no-op check.
            if self.local_revision == new_head:
                return False

            if self.id:
                # Record change
                self.change_set.create(
                    action=action,
                    user=user,
                    author=user,
                    details={
                        "new_head": new_head,
                        "previous_head": previous_head,
                    },
                )

                # The files have been updated and the signal receivers (addons)
                # might need to access the template
                self.drop_template_store_cache()

                # Run post update hook, this should be done with repo lock held
                # to avoid possible race with another update
                self.trigger_post_update(
                    previous_head=previous_head,
                    skip_push=skip_push,
                    user=user,
                    parse_after_update=parse_after_update,
                )
        return True

    @perform_on_link
    def trigger_post_update(
        self,
        *,
        previous_head: str,
        skip_push: bool,
        user: User | None,
        parse_after_update: bool = False,
    ) -> None:
        changed_files = self.repository.get_changed_files(compare_to=previous_head)
        vcs_post_update.send(
            sender=self.__class__,
            component=self,
            previous_head=previous_head,
            skip_push=skip_push,
            user=user,
            parse_after_update=parse_after_update,
            changed_files=changed_files,
        )
        for component in self.linked_children:
            vcs_post_update.send(
                sender=component.__class__,
                component=component,
                previous_head=previous_head,
                skip_push=skip_push,
                user=user,
                parse_after_update=parse_after_update,
                changed_files=changed_files,
            )

    def get_mask_matches(self, *, raise_on_timeout: bool = False) -> list[str]:
        """Return files matching current mask."""
        budget = PathMatchBudget()
        try:
            return self._get_mask_matches(budget, raise_on_timeout=raise_on_timeout)
        except PathMatchLimitError as error:
            if not raise_on_timeout:
                report_error(
                    "Component file mask scan limit exceeded", project=self.project
                )
                self.log_warning("file mask scan limit exceeded: %s", error)
            raise FileMaskTimeoutError(str(error)) from error

    def _get_mask_matches(
        self, budget: PathMatchBudget, *, raise_on_timeout: bool
    ) -> list[str]:
        prefix = path_separator(os.path.join(self.full_path, ""))
        matches = set()
        language_re = compile_regex(self.language_regex)
        language_timeout_reported = False

        for filename in bounded_glob(self.full_path, self.filemask, budget=budget):
            budget.check()
            path = path_separator(filename).replace(prefix, "")
            try:
                code = self.get_lang_code(path)
            except FileMaskTimeoutError:
                if not raise_on_timeout:
                    report_error("Component file mask timed out", project=self.project)
                    self.log_warning("file mask timed out for [%s]", path)
                raise
            try:
                language_match = regex_match(language_re, code)
            except TimeoutError:
                if raise_on_timeout:
                    raise
                if not language_timeout_reported:
                    report_error(
                        "Component language regex timed out", project=self.project
                    )
                    self.log_warning("language regex timed out for %s [%s]", code, path)
                    language_timeout_reported = True
                continue
            if language_match and code != "source":
                matches.add(path)
            else:
                self.log_info("skipping language %s [%s]", code, path)

        # Remove symlinked translations
        targets = set()
        for filename in sorted(matches):
            budget.check()
            try:
                resolved = self.repository.resolve_symlinks(filename)
            except RepositorySymlinkError:
                # Skip symlinks out of tree
                self.log_info("ignoring %s, invalid symlink", filename)
                matches.discard(filename)
            else:
                # Ignore symlinks to existing translations
                if resolved != filename:
                    if resolved in matches or resolved in targets:
                        self.log_info("ignoring %s, symlink to %s", filename, resolved)
                        matches.discard(filename)
                    else:
                        targets.add(resolved)

        budget.check()
        if self.has_template():
            # We do not want to show intermediate translation standalone
            if self.intermediate:
                matches.discard(self.intermediate)
            # We want to list template among translations as well
            matches.discard(self.template)
            result = [self.template, *sorted(matches)]
        else:
            result = sorted(matches)
        budget.check()
        return result

    def is_gettext_po_template(self) -> bool:
        """Check whether the base file should be handled as a gettext template."""
        if self.file_format != "po" or not self.new_base:
            return False
        if self.new_base.endswith(".pot"):
            return True
        if not self.new_base.endswith(".po"):
            return False

        code = self.get_lang_code(self.new_base, validate=True)
        if not code:
            return False

        try:
            return regex_match(self.language_regex, code) is None
        except (TimeoutError, regex.error):
            return False

    @staticmethod
    def _sort_alerts(alerts: Iterable[Alert]) -> list[Alert]:
        return sorted(
            alerts, key=lambda alert: (-alert.severity, alert.name, alert.pk or 0)
        )

    def _ordered_alerts(self) -> Iterable[Alert]:
        if "alert_set" in getattr(self, "_prefetched_objects_cache", {}):
            return self._sort_alerts(self.alert_set.all())
        return self.alert_set.order_component()

    @cached_property
    def all_active_alerts(self) -> list[Alert]:
        return [alert for alert in self._ordered_alerts() if not alert.is_dismissed]

    @cached_property
    def all_problem_alerts(self) -> list[Alert]:
        return [alert for alert in self.all_active_alerts if alert.is_problem]

    @cached_property
    def all_alerts(self) -> dict[str, Alert]:
        return {alert.name: alert for alert in self._ordered_alerts()}

    def update_alert_caches(self) -> None:
        if "all_alerts" in self.__dict__:
            self.__dict__["all_alerts"] = {
                item.name: item for item in self._sort_alerts(self.all_alerts.values())
            }
        if "all_active_alerts" in self.__dict__:
            self.__dict__["all_active_alerts"] = [
                item for item in self.all_alerts.values() if not item.is_dismissed
            ]
        if "all_problem_alerts" in self.__dict__:
            self.__dict__["all_problem_alerts"] = [
                item
                for item in self.all_active_alerts
                if item.severity >= AlertSeverity.ERROR
            ]

    def clear_prefetched_alerts(self) -> None:
        with suppress(AttributeError, KeyError):
            self._prefetched_objects_cache.pop("alert_set")

    @property
    def lock_alerts(self):
        if not self.effective_auto_lock_error:
            return []
        return [
            alert for alert in self.all_active_alerts if alert.name in LOCKING_ALERTS
        ]

    def trigger_alert(self, name: str, **kwargs) -> None:
        if name in self.alerts_trigger:
            self.alerts_trigger[name].append(kwargs)
        else:
            self.alerts_trigger[name] = [kwargs]

    def delete_alert(self, alert: str) -> None:
        if is_removed_component(self.pk):
            return
        alert_class = get_alert_class(alert)
        linked_children = list(self.linked_children) if alert_class.link_wide else []
        alert_exists = alert in self.all_alerts

        if alert not in LOCKING_ALERTS:
            if alert_exists:
                self._delete_alert(self.all_alerts[alert])
            for component in linked_children:
                component.delete_alert(alert)
            return

        if not alert_exists and not any(
            alert in component.all_alerts for component in linked_children
        ):
            return

        with transaction.atomic():
            locked_component = Component.objects.get_for_update(pk=self.pk)
            alert_obj = locked_component.alert_set.filter(name=alert).first()
            if alert_obj is not None:
                self._delete_alert(alert_obj, locked_component=locked_component)
            if alert_class.link_wide:
                for component in locked_component.linked_children:
                    component.delete_alert(alert)

    def _delete_alert(
        self, alert_obj: Alert, *, locked_component: Component | None = None
    ) -> None:
        alert = alert_obj.name
        alert_obj.delete()
        cached_alerts = self.__dict__.get("all_alerts")
        if cached_alerts is not None:
            cached_alerts.pop(alert, None)
        self.update_alert_caches()
        self.clear_prefetched_alerts()
        if (
            locked_component is not None
            and locked_component.locked
            and locked_component.effective_auto_lock_error
            and not locked_component.alert_set.filter(name__in=LOCKING_ALERTS).exists()
            and getattr(
                # The object might not exist
                locked_component.change_set.filter(action=ActionEvents.LOCK)
                .order_by("-id")
                .first(),
                "auto_status",
                None,
            )
        ):
            self.do_lock(user=None, lock=False, auto=True)

    def add_alert(self, alert: str, noupdate: bool = False, **details) -> None:
        if is_removed_component(self.pk):
            return
        alert_class = get_alert_class(alert)
        if alert in LOCKING_ALERTS and alert_class.link_wide:
            with transaction.atomic():
                Component.objects.get_for_update(pk=self.pk)
                self._add_alert(alert, noupdate=noupdate, **details)
                for component in self.linked_children:
                    component.add_alert(alert, noupdate=noupdate, **details)
            return

        self._add_alert(alert, noupdate=noupdate, **details)
        if alert_class.link_wide:
            for component in self.linked_children:
                component.add_alert(alert, noupdate=noupdate, **details)

    def _add_alert(self, alert: str, noupdate: bool = False, **details) -> None:
        alert_class = get_alert_class(alert)
        severity = alert_class.severity
        if alert in self.all_alerts:
            obj = self.all_alerts[alert]
            obj.refresh_from_db(
                fields=(
                    "details",
                    "severity",
                    "dismissed_at",
                    "dismissed_by",
                    "dismissal_reason",
                    "dismissal_fingerprint",
                )
            )
            created = False
        else:
            obj, created = self.alert_set.get_or_create(
                name=alert, defaults={"details": details, "severity": severity}
            )
            self.all_alerts[alert] = obj

        # Automatically lock on error
        if created and self.effective_auto_lock_error and alert in LOCKING_ALERTS:
            self.do_lock(user=None, lock=True, auto=True)

        # Update details with exception of component removal
        if not created:
            update_fields = []
            reopened = False
            details_changed = not noupdate and obj.details != details
            if obj.severity != severity:
                obj.severity = severity
                update_fields.append("severity")
            if details_changed:
                obj.details = details
                update_fields.append("details")
            if obj.is_dismissed and not noupdate:
                fingerprint = alert_class.get_dismissal_fingerprint(self, details)
                if obj.dismissal_fingerprint != fingerprint:
                    obj.timestamp = now()
                    obj.dismissed_at = None
                    obj.dismissed_by = None
                    obj.dismissal_reason = ""
                    obj.dismissal_fingerprint = ""
                    update_fields.extend(
                        (
                            "timestamp",
                            "dismissed_at",
                            "dismissed_by",
                            "dismissal_reason",
                            "dismissal_fingerprint",
                        )
                    )
                    reopened = True
            if update_fields or not noupdate:
                if reopened:
                    with transaction.atomic():
                        obj.save(update_fields=[*update_fields, "updated"])
                        self.change_set.create(
                            action=ActionEvents.ALERT_REOPENED,
                            user=InternalBot.ALERTS.get_user(),
                            alert=obj,
                            details={"alert": alert, "fingerprint": fingerprint},
                        )
                else:
                    obj.save(update_fields=[*update_fields, "updated"])

        self.update_alert_caches()
        self.clear_prefetched_alerts()

    def update_import_alerts(self, delete: bool = True) -> None:
        self.log_info("checking triggered alerts")
        for alert in get_import_alerts():
            if alert in self.alerts_trigger:
                self.add_alert(alert, occurrences=self.alerts_trigger[alert])
            elif delete:
                self.delete_alert(alert)
        self.alerts_trigger = {}

    def create_translations(
        self,
        *,
        force: bool = False,
        force_scan: bool = False,
        langs: list[str] | None = None,
        request: AuthenticatedHttpRequest | None = None,
        user: User | None = None,
        changed_template: bool = False,
        from_link: bool = False,
        change: int | None = None,
        preserve_pending_units: bool = False,
    ) -> bool:
        """Load translations from VCS."""
        if settings.CELERY_TASK_ALWAYS_EAGER:
            # Asynchronous processing not available, run the update
            # directly from the request processing.
            # NOTE: In case the lock cannot be acquired, an error will be raised.
            return self.create_translations_immediate(
                force=force,
                force_scan=force_scan,
                langs=langs,
                request=request,
                user=user,
                changed_template=changed_template,
                from_link=from_link,
                change=change,
                preserve_pending_units=preserve_pending_units,
            )

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.repository_context import (
            repository_task_inline_followups,
        )

        # Keep scans in the serialized repository task. Lock contention must
        # propagate to that task so it retains its reservation while retrying.
        if repository_task_inline_followups.get():
            return self.create_translations_immediate(
                force=force,
                force_scan=force_scan,
                langs=langs,
                request=request,
                user=user,
                changed_template=changed_template,
                from_link=from_link,
                change=change,
                preserve_pending_units=preserve_pending_units,
            )

        # Existing Celery VCS tasks scan inline, but retain their established
        # fallback to a separate load task when the scan lock is contended.
        if current_task and current_task.request.id:
            try:
                return self.create_translations_immediate(
                    force=force,
                    force_scan=force_scan,
                    langs=langs,
                    request=request,
                    user=user,
                    changed_template=changed_template,
                    from_link=from_link,
                    change=change,
                    preserve_pending_units=preserve_pending_units,
                )
            except WeblateLockTimeoutError:
                self.log_info("scheduling update in background after lock timeout")
        else:
            self.log_info("scheduling update in background")

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import perform_load

        load_user = user or (request.user if request is not None else None)
        self.queue_background_task(
            perform_load,
            pk=self.pk,
            force=force,
            force_scan=force_scan,
            langs=langs,
            changed_template=changed_template,
            from_link=from_link,
            change=change,
            preserve_pending_units=preserve_pending_units,
            user_id=load_user.id if load_user is not None else None,
        )
        return False

    @repository_changes
    def create_translations_immediate(
        self,
        *,
        force: bool = False,
        force_scan: bool = False,
        langs: list[str] | None = None,
        request: AuthenticatedHttpRequest | None = None,
        user: User | None = None,
        changed_template: bool = False,
        from_link: bool = False,
        change: int | None = None,
        preserve_pending_units: bool = False,
    ) -> bool:
        """
        Load translations from VCS synchronously.

        Should not be called directly, except from Celery tasks.
        """
        # In case the lock cannot be acquired, an error will be raised.
        with (
            self.start_tracing_span("create_translations"),
            self.repository.lock,
            self.lock,
        ):
            # The merge can update revisions and discover components after the
            # linked children were loaded for the pre-update hooks.
            self.__dict__.pop("linked_children", None)
            with source_project_gate(
                [
                    self.project_id,
                    *(child.project_id for child in self.linked_children),
                ],
                using=self._state.db or "default",
            ):
                return self._create_translations(
                    force=force,
                    force_scan=force_scan,
                    langs=langs,
                    request=request,
                    user=user,
                    changed_template=changed_template,
                    from_link=from_link,
                    change=change,
                    preserve_pending_units=preserve_pending_units,
                )

    def check_template_valid(self) -> None:
        if self._template_check_done:
            return
        if self.has_template():
            # Avoid parsing if template is invalid
            try:
                self.template_store.check_valid()
            except (ValueError, FileParseError) as exc:
                raise InvalidTemplateError(info=str(exc)) from exc
        self._template_check_done = True

    @source_operation_method
    def _create_translations(  # ruff: ignore[complex-structure, too-many-statements]
        self,
        *,
        force: bool = False,
        force_scan: bool = False,
        langs: list[str] | None = None,
        request: AuthenticatedHttpRequest | None = None,
        user: User | None = None,
        changed_template: bool = False,
        from_link: bool = False,
        change: int | None = None,
        preserve_pending_units: bool = False,
    ) -> bool:
        """Load translations from VCS."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import update_enforced_checks

        user = user or self.get_update_user(request)

        self.store_background_task()

        # Store the revision as add-ons might update it later
        current_revision = self.versioned_revision(self.local_revision)

        if (
            self.processed_revision == current_revision
            and self.local_revision
            and not force
            and not force_scan
        ):
            self.log_info("this revision has been already parsed, skipping update")
            if self.translations_count != -1 and self.linked_children:
                self.translations_progress = 0
                self.translations_count = max(
                    1,
                    sum(
                        child.translation_set.count() for child in self.linked_children
                    ),
                )
            was_change = self._create_linked_translations(
                force=force,
                force_scan=force_scan,
                langs=langs,
                request=request,
                user=user,
                change=change,
                preserve_pending_units=preserve_pending_units,
            )
            if was_change:
                self.invalidate_cache()
            self.progress_step(100)
            return was_change

        # Ensure we start from fresh template
        self.drop_template_store_cache()
        self.unload_sources()
        self.needs_cleanup = False
        self.updated_sources = set()
        self.alerts_trigger = {}
        self.start_batched_checks()
        self.start_batched_memory()
        was_change = False
        translations = {}
        languages = {}
        matches = self.get_mask_matches()

        source_file = self.template

        if not self.has_template():
            # This creates the translation when necessary
            translation = self.source_translation

            if self.is_gettext_po_template() and os.path.exists(
                self.get_new_base_filename()
            ):
                # Process template file as source to include additional metadata
                matches = [self.new_base, *matches]
                source_file = self.new_base
            else:
                # Always include source language to avoid parsing matching files
                languages[self.source_language.code] = translation
                translations[translation.id] = translation

            # Delete old source units after change from monolingual to bilingual
            if changed_template:
                translation.unit_set.all().delete()

        if self.translations_count != -1:
            self.translations_progress = 0
            self.translations_count = len(matches) + sum(
                c.translation_set.count() for c in self.linked_children
            )
        for pos, path in enumerate(matches):
            if not self._sources_prefetched and path != source_file:
                self.preload_sources()
            with transaction.atomic():
                if path == source_file:
                    code = self.source_language.code
                else:
                    code = self.get_lang_code(path)
                if langs is not None and code not in langs:
                    self.log_info("skipping %s", path)
                    continue

                self.log_info(
                    "checking %s (%s) [%d/%d]", path, code, pos + 1, len(matches)
                )
                lang = Language.objects.auto_get_or_create(
                    code=self.get_language_alias(code),
                    languages_cache=self.project.languages_cache,
                )
                if lang.code in languages:
                    codes = f"{code}, {languages[lang.code].language_code}"
                    filenames = f"{path}, {languages[lang.code].filename}"
                    detail = f"{lang.code} ({codes})"
                    self.log_warning("duplicate language found: %s", detail)
                    self.trigger_alert(
                        "DuplicateLanguage",
                        codes=codes,
                        language_code=lang.code,
                        filenames=filenames,
                    )
                    continue
                try:
                    translation = Translation.objects.check_sync(
                        self,
                        lang,
                        code,
                        path,
                        force=force,
                        request=request,
                        user=user,
                        change=change,
                        preserve_pending_units=preserve_pending_units,
                    )
                except InvalidTemplateError as error:
                    self.log_warning(
                        "skipping update due to error in parsing template: %s",
                        error.__cause__,
                    )
                    self.handle_parse_error(error.__cause__, filename=self.template)
                    self.update_import_alerts()
                    raise error.__cause__ from error  # pylint: disable=raising-non-exception
                was_change |= bool(translation.reason)
                translations[translation.id] = translation
                languages[lang.code] = translation
                # Unload the store to save memory as we won't need it again
                translation.drop_store_cache()
                # Remove fuzzy flag on template name change
                if changed_template and self.template:
                    translation.unit_set.filter(state__in=FUZZY_STATES).update(
                        state=STATE_TRANSLATED
                    )
                self.progress_step()
            self.run_batched_memory()

        # Delete possibly no longer existing translations
        if langs is None:
            todelete = list(
                self.translation_set.exclude(id__in=translations.keys()).select_related(
                    "language"
                )
            )
            if todelete:
                self.needs_cleanup = True
                with transaction.atomic():
                    self.log_info(
                        "removing stale translations: %s",
                        ",".join(trans.language.code for trans in todelete),
                    )
                    Change.objects.bulk_create(
                        Change(
                            component=self,
                            action=ActionEvents.REMOVE_TRANSLATION,
                            target=translation.filename,
                            user=user,
                            author=user,
                        )
                        for translation in todelete
                    )
                    Translation.objects.filter(
                        id__in=[translation.id for translation in todelete]
                    ).delete()
                    if not self.is_glossary:
                        # ruff: ignore[import-outside-top-level]
                        from weblate.glossary.tasks import cleanup_stale_glossaries

                        cleanup_stale_glossaries.delay_on_commit(self.project.id)
                    # Indicate a change to invalidate stats
                    was_change = True

        # Update import alerts
        self.update_import_alerts()
        update_alerts(self, {"NoMaskMatches"})

        was_change |= self._create_linked_translations(
            force=force,
            force_scan=force_scan,
            langs=langs,
            request=request,
            user=user,
            change=change,
            preserve_pending_units=preserve_pending_units,
        )

        # Update flags
        if was_change:
            self.invalidate_cache()

        # Schedule background cleanup if needed
        if self.needs_cleanup and not self.template:
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.tasks import cleanup_component

            cleanup_component.delay_on_commit(self.id)

        if was_change:
            if self.needs_variants_update:
                self.update_variants()
            # Add-ons need the reconciled units and refreshed statistics.
            transaction.on_commit(
                capture_change_origin(
                    lambda: component_post_update.send(
                        sender=self.__class__, component=self
                    )
                )
            )
            self.schedule_sync_terminology()

        self.unload_sources()
        self.run_batched_memory()
        self.batch_memory = False
        self.run_batched_checks()

        # Update last processed revision
        with transaction.atomic():
            Component.objects.get_for_update(pk=self.pk)
            self.processed_revision = current_revision
            # Avoid using save() here
            Component.objects.filter(pk=self.pk).update(
                processed_revision=current_revision
            )

        effective = self.get_effective_setting("enforced_checks")
        if effective:
            update_enforced_checks.delay_on_commit(component=self.pk)

        self.log_info("updating completed")
        return was_change

    def _create_linked_translations(
        self,
        *,
        force: bool,
        force_scan: bool,
        langs: list[str] | None,
        request: AuthenticatedHttpRequest | None,
        user: User,
        change: int | None,
        preserve_pending_units: bool,
    ) -> bool:
        was_change = False
        for pos, component in enumerate(self.linked_children):
            component.log_info(
                "updating linked project [%d/%d]", pos + 1, len(self.linked_children)
            )
            component.translations_count = -1
            try:
                was_change |= component.create_translations_immediate(
                    force=force,
                    force_scan=force_scan,
                    langs=langs,
                    request=request,
                    user=user,
                    from_link=True,
                    change=change,
                    preserve_pending_units=preserve_pending_units,
                )
            except FileParseError as error:
                if not isinstance(error.__cause__, FileNotFoundError):
                    report_error("Failed linked component update", project=self.project)
        return was_change

    def start_batched_checks(self) -> None:
        self.batch_checks = True
        self.batched_checks = set()

    def start_batched_memory(self) -> None:
        self.batch_memory = True
        self.batched_memory = []

    def add_batched_memory_update(self, payload: MemoryUpdatePayload) -> None:
        self.batched_memory.append(payload)

    def run_batched_memory(self) -> None:
        payloads = self.batched_memory

        self.batched_memory = []

        if not payloads:
            return

        if settings.CELERY_TASK_ALWAYS_EAGER:
            update_memory_bulk(payloads)
        else:
            schedule_memory_updates(payloads)

    def run_batched_checks(self) -> None:
        from weblate.automation.context import automation_origin  # ruff: ignore[import-outside-top-level]

        source_unit_ids = list(self.updated_sources)
        batched_checks = list(self.batched_checks)
        batch_mode = self.batch_checks

        self.updated_sources = set()
        self.batch_checks = False
        self.batched_checks = set()

        if not source_unit_ids and not batched_checks:
            return

        # ruff: ignore[import-outside-top-level]
        from weblate.checks.tasks import finalize_component_checks

        if settings.CELERY_TASK_ALWAYS_EAGER or automation_origin.get():
            transaction.on_commit(
                capture_change_origin(
                    partial(
                        finalize_component_checks,
                        self.id,
                        source_unit_ids,
                        batched_checks,
                        batch_mode=batch_mode,
                    )
                ),
                using=self._state.db,
            )
        else:
            finalize_component_checks.delay_on_commit(
                self.id,
                source_unit_ids,
                batched_checks,
                batch_mode=batch_mode,
            )

    def _invalidate_trigger(self, *, serialize_stats: bool) -> None:
        if not serialize_stats:
            self._invalidate_scheduled = False
        self.log_info("updating stats caches")
        self.stats.update_language_stats(serialize_stats=serialize_stats)
        self.invalidate_glossary_cache()

    def invalidate_cache(self, *, serialize_stats: bool = False) -> None:
        # A check rebuild must survive a pending ordinary invalidation. Register
        # it separately so a rollback can still discard it at its own savepoint.
        if not serialize_stats:
            if self._invalidate_scheduled:
                return
            self._invalidate_scheduled = True

        transaction.on_commit(
            capture_change_origin(
                partial(self._invalidate_trigger, serialize_stats=serialize_stats)
            )
        )

    @cached_property
    def glossary_sources_key(self) -> str:
        return f"component-glossary-v3-{self.pk}"

    @cached_property
    def glossary_source_index(self):
        from weblate.glossary.models import get_glossary_source_index  # ruff: ignore[import-outside-top-level]

        key = f"{self.glossary_sources_key}-index"
        result = cache.get(key)
        if result is None:
            result = get_glossary_source_index(self)
            cache.set(key, result, 24 * 3600)
        return result

    @cached_property
    def glossary_sources(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.glossary.models import get_glossary_sources

        result = cache.get(self.glossary_sources_key)
        if result is None:
            result = get_glossary_sources(self)
            cache.set(self.glossary_sources_key, result, 24 * 3600)
        return result

    def invalidate_glossary_cache(self, *, force: bool = False) -> None:
        if not self.is_glossary and not force:
            return
        cache.delete_many(
            [self.glossary_sources_key, f"{self.glossary_sources_key}-index"]
        )
        self.__dict__.pop("glossary_source_index", None)
        self.project.invalidate_glossary_cache()
        for project in self.cached_links:
            project.invalidate_glossary_cache()
        if "glossary_sources" in self.__dict__:
            del self.__dict__["glossary_sources"]

    def _update_glossary_configuration(
        self, *, update_checks: bool, sync_terminology: bool
    ) -> None:
        """Apply glossary configuration changes after the database commit."""
        self.invalidate_glossary_cache(force=True)
        if update_checks:
            for project in (self.project, *self.cached_links):
                project.schedule_component_check_updates()
        if sync_terminology:
            self.schedule_sync_terminology()

    def get_lang_code(self, path, validate=False):
        """Parse language code from path."""
        # Directly return source language code unless validating
        if not validate and path == self.template:
            return self.source_language.code
        # Parse filename
        matches = self._match_filemask(path)

        if not matches or not matches.lastindex:
            if path == self.template:
                return self.source_language.code
            return ""

        # Use longest matched code
        code = max(matches.groups(), key=len)

        # Remove possible encoding part
        if "." in code and (".utf" in code.lower() or ".iso" in code.lower()):
            return code.split(".")[0]
        return code

    def sync_git_repo(
        self,
        *,
        validate: bool = False,
        skip_push: bool = False,
        skip_commit: bool = False,
        parse_after_update: bool = False,
        raise_update_errors: bool = True,
    ) -> bool:
        """Bring VCS repo in sync with current model."""
        if self.is_repo_link:
            return True
        if skip_push is None:
            skip_push = validate
        if not self.is_repo_local and not self.repository.is_valid():
            with self.repository.lock:
                self.repository.clone_from(self.repo)

        self.configure_repo(validate, pull=False)
        if self.id:
            if not self.update_remote_branch(validate, user=get_acting_user()):
                return False
            if not skip_commit:
                self.commit_pending("sync", None, skip_push=skip_push)
            self.configure_branch()
            # Update existing repo
            return (
                self.update_branch(
                    skip_push=skip_push,
                    parse_after_update=parse_after_update,
                    raise_update_errors=raise_update_errors,
                )
                is not None
            )
        # Reset to upstream in case not yet saved model (this is called
        # from the clean method only)
        with self.repository.lock:
            self.update_remote_branch(validate, user=get_acting_user())
            self.configure_branch()
            self.repository.reset()
        return True

    def set_default_branch(self) -> None:
        """Set default VCS branch if empty."""
        if not self.branch and not self.is_repo_link:
            if self.repository_class.component_requires_branch:
                return
            self.branch = self.repository_class.get_remote_branch(self.repo)
            self.drop_repository_cache()

    def clean_category(self) -> None:
        if self.category and self.category.project != self.project:
            raise ValidationError(
                {"category": gettext("Category does not belong to this project.")}
            )

    def clean_repo_link(self) -> None:
        """Validate repository link."""
        if self.is_repo_link:
            try:
                repo = Component.objects.get_linked(self.repo)
            except (
                Component.DoesNotExist,
                Component.MultipleObjectsReturned,
                ValueError,
            ) as error:
                raise ValidationError(
                    {
                        "repo": gettext(
                            "Invalid link to a Weblate project, "
                            "use weblate://project/component."
                        )
                    }
                ) from error
            if repo is not None and repo.is_repo_link:
                raise ValidationError(
                    {
                        "repo": gettext(
                            "Invalid link to a Weblate project, "
                            "cannot link to linked repository!"
                        )
                    }
                )
            if repo.pk == self.pk:
                raise ValidationError(
                    {
                        "repo": gettext(
                            "Invalid link to a Weblate project, "
                            "cannot link it to itself!"
                        )
                    }
                )
            if self.pk and self.component_set.exists():
                raise ValidationError(
                    {
                        "repo": gettext(
                            "Other components already link to this repository. "
                            "Update those links before linking this component."
                        )
                    }
                )
            # Push repo is not used with link
            for setting in ("push", "branch", "push_branch"):
                if getattr(self, setting):
                    raise ValidationError(
                        {setting: self.LINKED_REPOSITORY_SETTING_MESSAGE}
                    )
        # Make sure we are not using stale link even if link is not present.
        try:
            self.refresh_linked_component()
        except RepositoryPathError as error:
            raise ValidationError(
                {"slug": gettext("Repository path for this component is not valid.")}
            ) from error

    def clean_lang_codes(self, matches: list[str]) -> None:
        """Validate that there are no double language codes."""
        if not matches and not self.is_valid_base_for_new():
            raise ValidationError(
                {"filemask": gettext("The file mask did not match any files.")}
            )
        langs: dict[str, str] = {}
        existing_langs: set[str] = set()

        for match in matches:
            if match == self.template:
                lang = self.source_language
            else:
                code = self.get_lang_code(match, validate=True)
                lang = validate_language_code(
                    self.get_language_alias(code), match, True
                )
            if lang.code in langs:
                message = gettext(
                    "There is more than one file for %(language)s language: "
                    "%(filename1)s, %(filename2)s "
                    "Please adjust the file mask and use components for translating "
                    "different resources."
                ) % {
                    "language": lang,
                    "filename1": match,
                    "filename2": langs[lang.code],
                }
                raise ValidationError({"filemask": message})

            langs[lang.code] = match
            if lang.id:
                existing_langs.add(lang.code)

        # No languages matched our definition
        if not existing_langs and langs:
            message = gettext(
                "Could not find any matching language, please check the file mask."
            )
            raise ValidationError({"filemask": message})

    def clean_files(self, matches: list[str]) -> None:
        """Validate that translation files can be parsed."""
        errors: list[tuple[str, Exception]] = []
        dir_path = self.full_path
        for match in matches:
            try:
                store = self.file_format_cls(  # pylint: disable=too-many-function-args,unexpected-keyword-arg
                    self.check_file_is_valid(os.path.join(dir_path, match)),
                    self.template_store,
                    file_format_params=self.file_format_params,
                    file_validator=self.check_file_is_valid,
                )
                store.check_valid()
            except Exception as error:
                errors.append((match, error))
        if errors:
            if len(errors) == 1:
                msg = format_html(
                    gettext("Could not parse {file}: {error}"),
                    file=format_html("<code>{}</code>", errors[0][0]),
                    error=errors[0][1],
                )
            else:
                msg = format_html(
                    "{}<br>{}",
                    ngettext(
                        "Could not parse %d matched file.",
                        "Could not parse %d matched files.",
                        len(errors),
                    )
                    % len(errors),
                    format_html_join(
                        mark_safe("<br>"),
                        "<code>{}</code>: {}",
                        errors,
                    ),
                )
            raise ValidationError({"filemask": msg})

    def is_valid_base_for_new(
        self, errors: list[Exception] | None = None, fast: bool = False
    ) -> bool:
        filename = self.get_new_base_filename()
        template = self.has_template()
        return self.file_format_cls.is_valid_base_for_new(
            filename,
            template,
            errors,
            fast=fast,
            file_format_params=self.file_format_params,
            file_validator=self.check_file_is_valid,
        )

    def clean_new_lang(self) -> None:
        """Validate new language choices."""
        # Validate if new base is configured or language adding is set
        if (
            not self.new_base and self.effective_new_lang not in {"add", "existing"}
        ) or not self.file_format:
            return
        # File is valid or no file is needed
        errors: list[Exception] = []
        if self.is_valid_base_for_new(errors):
            return
        # File is needed, but not present
        if not self.new_base:
            message = gettext(
                "You have set up Weblate to add new translation "
                "files, but did not provide a base file to do that."
            )
            raise ValidationError({"new_base": message, "new_lang": message})
        filename = self.get_new_base_filename()
        # File is present, but does not exist
        if not os.path.exists(filename):
            raise ValidationError({"new_base": gettext("File does not exist.")})
        # File is present, but it is not valid
        if errors:
            message = format_html(
                "{} {}",
                gettext("Could not parse base file for new translations:"),
                format_html_join_comma("{}", list_to_tuples(errors)),
            )
            raise ValidationError({"new_base": message})
        raise ValidationError(
            {"new_base": gettext("Unrecognized base file for new translations.")}
        )

    def clean_template_settings(self) -> None:
        """Validate template settings without accessing repository files."""
        # Test for unexpected template usage
        if (
            self.template
            and self.file_format
            and self.file_format_cls.monolingual is False
        ):
            msg = gettext("You can not use a base file for bilingual translation.")
            raise ValidationError({"template": msg, "file_format": msg})

        # Validate manage units against file format capabilities
        if (
            self.manage_units
            and not self.file_format_cls.can_add_unit
            and not self.file_format_cls.can_delete_unit
        ):
            msg = gettext(
                "Adding and removing strings is not supported with this file format."
            )
            raise ValidationError({"manage_units": msg})

        if self.edit_template and not self.file_format_cls.can_edit_base:
            msg = gettext("Editing template is not supported with this file format.")
            raise ValidationError({"edit_template": msg})

        # Prohibit intermediate usage without template
        if self.intermediate and not self.template:
            msg = gettext(
                "An intermediate language file can not be used "
                "without an editing template."
            )
            raise ValidationError({"template": msg, "intermediate": msg})
        if self.intermediate and self.intermediate == self.template:
            raise ValidationError(
                {
                    # Translators: it refers to the intermediate field in the form
                    "intermediate": gettext(
                        "An intermediate language file has to be different from "
                        "monolingual base language file. You can probably keep it "
                        "empty."
                    )
                }
            )
        if self.intermediate and not self.edit_template:
            msg = gettext(
                "An intermediate language file can not be used "
                "without an editing template."
            )
            raise ValidationError({"edit_template": msg, "intermediate": msg})

        # Special case for Gettext
        if self.template.endswith(".pot") and self.filemask.endswith(".po"):
            msg = gettext("Using a .pot file as base file is unsupported.")
            raise ValidationError({"template": msg})

        if not self.has_template() and self.file_format_cls.monolingual:
            msg = gettext(
                "You can not use a monolingual translation without a base file."
            )
            raise ValidationError({"template": msg})

    def clean_template(self) -> None:
        """Validate template files in the repository."""
        # Validate template loading
        if self.has_template():
            self.create_template_if_missing()
            full_path = self.get_template_filename()
            if full_path is None or not os.path.exists(full_path):
                raise ValidationError({"template": gettext("File does not exist.")})

            try:
                self.template_store.check_valid()
            except (FileParseError, ValueError) as error:
                msg = gettext("Could not parse translation base file: %s") % str(error)
                raise ValidationError({"template": msg}) from error

            try:
                code = self.get_lang_code(self.template, validate=True)
            except RegexCompileLimitError as error:
                raise ValidationError(
                    gettext("Could not validate the file mask against the base file.")
                ) from error
            lang = validate_language_code(
                self.get_language_alias(code), self.template, required=False
            )
            if lang:
                lang_code = lang.base_code
                if lang_code != self.source_language.base_code:
                    msg = gettext(
                        "Template language ({0}) does not match source language ({1})!"
                    ).format(lang_code, self.source_language.code)
                    raise ValidationError({"template": msg, "source_language": msg})

    def validate_repository_compatibility(self, *, retry: bool = True) -> None:
        """Validate repository URLs without merging remote changes."""
        self.repository.validate_pull_url(self.repo)
        if self.push:
            self.repository.validate_push_url(self.push)
        while True:
            try:
                self.repository.validate_remote_compatibility(self.repo, self.branch)
            except RepositoryError as error:
                error_text = self.error_text(error)
                if retry and should_auto_add_ssh_host_key(error_text):
                    self.add_ssh_host_key()
                    retry = False
                    continue
                raise
            return

    def validate_repository_access(self, *, validate_worktree: bool) -> None:
        """Validate repository access using the appropriate depth."""
        if (
            validate_worktree
            or not self.repository_class.supports_remote_compatibility_validation
            or not self.repository.is_valid()
        ):
            self.sync_git_repo(validate=True, skip_push=True)
        else:
            self.validate_repository_compatibility()

    def clean_push_url(self) -> None:
        """Validate push URL without accessing the pull repository."""
        if self.is_repo_local and self.push:
            raise ValidationError(
                {"push": gettext("Push URL is not used without a remote repository.")}
            )
        try:
            self.repository.validate_push_url(self.push)
        except RepositoryError as error:
            msg = gettext("Could not validate push URL: %s") % self.error_text(error)
            raise ValidationError({"push": msg}) from error

    def clean_push_branch_settings(self) -> None:
        """Validate push branch settings."""
        if (
            issubclass(self.repository_class, GitMergeRequestBase)
            and self.push
            and CreateMergeRequest.get_value(self.vcs_params)
        ):
            if self.branch == self.push_branch:
                msg = gettext(
                    "Pull and push branches cannot be the same when using pull/merge requests and not pushing to a fork."
                )
                raise ValidationError({"push_branch": msg})

            if not self.push_branch:
                msg = gettext(
                    "Push branch cannot be empty when using pull/merge requests and not pushing to a fork."
                )
                raise ValidationError({"push_branch": msg})

    def clear_inapplicable_repository_fields(self) -> tuple[str, ...]:
        """Clear settings managed by the repository backend."""
        fields = self.repository_class.component_clear_fields
        for field in fields:
            setattr(self, field, "")
        return fields

    def clean_repository_integration(self) -> None:
        """Validate integration settings without accessing the checkout or remote."""
        self.clear_inapplicable_repository_fields()
        if self.repository_class.component_requires_branch and not self.branch:
            raise ValidationError(
                {
                    "branch": gettext(
                        "Repository branch is required for this integration."
                    )
                }
            )
        self.repository_class.validate_component(self)

    def clean_repo(
        self,
        *,
        validate_worktree: bool = True,
        redirect_retry: bool = True,
    ) -> None:
        using = router.db_for_write(type(self), instance=self)
        # Discovery can already hold the repository lock. Linked validation
        # creates no checkout, so defer the tree lock to save() for links.
        with (
            nullcontext() if self.is_repo_link else self._creation_path_lock(using),
            repository_validation_deadline(),
        ):
            self._clean_repo_with_deadline(
                validate_worktree=validate_worktree,
                redirect_retry=redirect_retry,
            )

    def _clean_repo_with_deadline(
        self,
        *,
        validate_worktree: bool,
        redirect_retry: bool,
    ) -> None:
        self.clean_repo_link()
        if self.is_repo_link:
            return None

        # Bail out on failed repo validation
        if self.repo is None:
            return None

        if not self.is_repo_local and self.repo == "local:":
            raise ValidationError(
                {"vcs": gettext("Choose No remote repository for local: URL.")}
            )

        if self.is_repo_local and self.push:
            raise ValidationError(
                {"push": gettext("Push URL is not used without a remote repository.")}
            )

        self.clean_repository_integration()

        self.clean_branches()
        self.clean_push_branch_settings()

        # Validate VCS repo
        try:
            self.set_default_branch()
            self.clean_branches()
            self.clean_push_branch_settings()
            self.validate_repository_access(validate_worktree=validate_worktree)
        except RepositoryRedirectError as error:
            if redirect_retry and self.stage_repository_redirect("repo", error):
                return self.clean_repo(
                    validate_worktree=validate_worktree,
                    redirect_retry=False,
                )
            text = self.error_text(error)
            msg = gettext("Could not update repository: %s") % text
            raise ValidationError({"repo": msg}) from error
        except RepositoryError as error:
            text = self.error_text(error)
            if is_ssh_host_key_mismatch_error(text):
                raise self.ssh_host_key_error(mismatch=True) from error
            if is_ssh_host_key_verification_error(text):
                raise self.ssh_host_key_error(mismatch=False) from error
            if "terminal prompts disabled" in text:
                raise ValidationError(
                    {
                        "repo": gettext(
                            "Your push URL seems to miss credentials. Either provide "
                            "them in the URL or use SSH with key based authentication."
                        )
                    }
                ) from error
            if self._validation_checkout is not None:
                # The discovery task can retry a failed checkout without
                # making the webhook sender redeliver the creation event.
                raise
            msg = gettext("Could not update repository: %s") % text
            raise ValidationError({"repo": msg}) from error

        return None

    def has_only_push_url_changed(self, old: Component | None) -> bool:
        """Check whether repository validation can be limited to push URL."""
        return (
            old is not None
            and old.vcs == self.vcs
            and old.repo == self.repo
            and old.push != self.push
            and old.branch == self.branch
            and old.filemask == self.filemask
            and old.language_regex == self.language_regex
        )

    def clean_branches(self) -> None:
        """Validate VCS branch names."""
        repository_class = self.repository_class
        if not issubclass(repository_class, GitRepository):
            return

        for field, message in (
            ("branch", gettext("Invalid repository branch: %s")),
            ("push_branch", gettext("Invalid push branch: %s")),
        ):
            branch = getattr(self, field)
            if not branch:
                continue
            try:
                repository_class.validate_branch_name(branch)
            except RepositoryError as error:
                error_message = error.get_message()
                if issubclass(repository_class, GitWithGerritRepository):
                    for prefix in ("refs/heads/", "refs/for/"):
                        if branch.startswith(prefix):
                            short_branch = branch.removeprefix(prefix)
                            hint = gettext(
                                "Use %(branch)s instead of %(ref)s; Weblate "
                                "and git-review add the Gerrit refs automatically."
                            ) % {"branch": short_branch, "ref": branch}
                            error_message = f"{error_message} {hint}"
                            break
                raise ValidationError({field: message % error_message}) from error

    def clean_file_format_params(self) -> None:
        for param in [
            p for p in FILE_FORMATS_PARAMS if p.name in self.file_format_params
        ]:
            if not param.supports_format(self.file_format):
                message = gettext(
                    "The parameter '%(param)s' is not applicable for the file format '%(format)s'."
                ) % {"param": param.name, "format": self.file_format}
                raise ValidationError({"file_format_params": message})

    def clean_vcs_params(self) -> None:
        for param in [p for p in VCS_PARAMS if p.name in self.vcs_params]:
            if not param.supports_vcs(self.vcs):
                message = gettext(
                    "The parameter '%(param)s' is not applicable for the version control system '%(vcs)s'."
                ) % {"param": param.name, "vcs": self.vcs}
                raise ValidationError({"vcs_params": message})
        self.clean_direct_push_credentials()

    def clean_direct_push_credentials(self) -> None:
        """
        Validate that turning off merge requests leaves a usable push target.

        Merge request backends normally push to a fork they authenticate with
        the hosting credentials. Without a merge request the changes go to the
        source repository instead, which an unauthenticated HTTP URL cannot do.
        """
        if not CreateMergeRequest.supports_vcs(self.vcs):
            return
        if CreateMergeRequest.get_value(self.vcs_params):
            return
        repository_class = VCS_REGISTRY.get_unfiltered(self.vcs)
        if repository_class is None or repository_class.provides_push_credentials:
            return
        parsed = urlparse(self.push or self.repo)
        if parsed.scheme in {"http", "https"} and not parsed.username:
            raise ValidationError(
                {
                    "vcs_params": gettext(
                        "Pushing without a merge request needs write access to the "
                        "repository. Configure a push URL with credentials, or use "
                        "an SSH repository URL."
                    )
                }
            )

    def clean_integration_locked_fields(self, old: Component) -> None:
        """Validate fields managed by an existing repository integration."""
        vcs_backend = VCS_REGISTRY.get(old.vcs)
        if vcs_backend is None:
            return

        errors: dict[str, Any] = {}
        for field in vcs_backend.component_lock_fields:
            old_value = getattr(old, field)
            value = getattr(self, field)
            if field in vcs_backend.component_clear_fields and not value:
                setattr(self, field, "")
                continue
            if old_value == value:
                if field in vcs_backend.component_clear_fields:
                    setattr(self, field, "")
                continue
            errors[field] = self.INTEGRATION_LOCKED_FIELD_MESSAGE

        if errors:
            raise ValidationError(errors)

    def clean_vcs_change(self, old: Component) -> None:
        """Reject backend switches outside the component settings choices."""
        if self.vcs not in VCS_REGISTRY.allowed_component_vcs_choices(old.vcs):
            raise ValidationError(
                {
                    "vcs": gettext(
                        "Version control system cannot be changed to this backend."
                    )
                }
            )

    def clean_fields(self, exclude: Collection[str] | None = None) -> None:
        """Validate inherited settings without changing their stored overrides."""
        excluded = set(exclude or ())
        inherited = {
            name
            for name in INHERITABLE_COMPONENT_SETTINGS
            if name not in excluded and self.uses_project_setting(name)
        }
        errors: dict[str, list[ValidationError]] = {}
        try:
            super().clean_fields(exclude=excluded | inherited)
        except ValidationError as error:
            error.update_error_dict(errors)

        for name in inherited:
            try:
                value = self.get_effective_setting(name)
            except ObjectDoesNotExist:
                # Let relationship validation report missing parents.
                continue
            field = cast("models.Field", self._meta.get_field(name))
            raw_value = value.pk if isinstance(value, models.Model) else value
            if field.blank and raw_value in field.empty_values:
                continue
            try:
                field.clean(raw_value, self)
            except ValidationError as error:
                errors[name] = error.error_list

        if errors:
            raise ValidationError(errors)

    def clean(self) -> None:
        """
        Validate component parameters.

        - validation fetches repository
        - it tries to find translation files and checks that they are valid
        """
        try:
            self.clean_model_settings()
            self._clean_repository_settings()
        except FileMaskTimeoutError as error:
            report_error(
                "Component file mask validation timed out", project=self.project
            )
            raise ValidationError(
                {
                    "filemask": gettext(
                        "The file mask is too complex and took too long to evaluate."
                    )
                }
            ) from error
        except RepositoryPathError as error:
            raise ValidationError(
                {"slug": gettext("Repository path for this component is not valid.")}
            ) from error

    def can_validate_repository_compatibility(self, old: Component | None) -> bool:
        """Check whether repository validation can avoid worktree updates."""
        return (
            old is not None
            and self.repository_class.supports_remote_compatibility_validation
            and old.vcs == self.vcs
            and old.branch == self.branch
            and old.filemask == self.filemask
            and old.language_regex == self.language_regex
            and old.template == self.template
            and old.intermediate == self.intermediate
            and old.new_base == self.new_base
            and old.file_format == self.file_format
            and old.file_format_params == self.file_format_params
        )

    def clean_model_settings(self) -> None:
        """Validate component settings that do not require repository access."""
        validate_enforced_checks(self.enforced_checks)
        self.drop_file_format_cache()
        if self.project_id is None:
            return
        if (
            self.pk
            and Component.objects.filter(pk=self.pk)
            .exclude(project_id=self.project_id)
            .exists()
        ):
            from weblate.auth.models import validate_component_project_move  # ruff: ignore[import-outside-top-level]

            validate_component_project_move((self.pk,))
        if settings.OFFER_HOSTING and self.project.use_shared_tm and self.restricted:
            raise ValidationError(
                {
                    "restricted": gettext(
                        "A component can not be restricted while its project uses shared translation memory."
                    )
                }
            )
        if self.effective_new_lang == "url" and not self.project.instructions:
            msg = gettext(
                "Please either fill in an instruction URL "
                "or use a different option for adding a new language."
            )
            raise ValidationError({"new_lang": msg})

        # Skip validation if we don't have valid project
        if not self.file_format:
            return

        if self.id:
            old = Component.objects.get(pk=self.id)
            self.clean_vcs_change(old)
            self.clean_integration_locked_fields(old)
            self.check_rename(old, validate=True)
            if old.source_language != self.source_language:
                # Might be implemented in future, but needs to handle:
                # - properly toggle read-only flag for source translation
                # - remap screenshots to different units
                # - remap source string comments
                # - possibly adjust other metadata
                raise ValidationError(
                    {
                        "source_language": gettext(
                            "Source language can not be changed, "
                            "please recreate the component instead."
                        )
                    }
                )

        if self._validation_checkout is None:
            self.clean_unique_together()
        self.clean_category()

        # File format parameters
        self.clean_file_format_params()

        # Version control parameters
        self.clean_vcs_params()

        # Suggestions
        if self.suggestion_autoaccept and not self.suggestion_voting:
            msg = gettext(
                "Accepting suggestions automatically only works with voting turned on."
            )
            raise ValidationError(
                {"suggestion_autoaccept": msg, "suggestion_voting": msg}
            )

        if self.key_filter and not self.has_template():
            raise ValidationError(
                {
                    "key_filter": gettext(
                        "To use the key filter, the file format must be monolingual."
                    )
                }
            )

        self.clean_template_settings()

    def _clean_repository_settings(self) -> None:
        """Validate component settings that require repository access."""
        # Skip validation if we don't have valid project
        if self.project_id is None or not self.file_format:
            return

        # Check if we should rename
        changed_git = True
        was_renamed = False
        old = None
        if self.id:
            old = Component.objects.get(pk=self.id)
            was_renamed = self.check_rename(old, validate=True)
            changed_git = (
                (old.vcs != self.vcs)
                or (old.repo != self.repo)
                or (old.push != self.push)
                or (old.branch != self.branch)
                or (old.filemask != self.filemask)
                or (old.language_regex != self.language_regex)
            )

        # Check repo if config was changes
        if changed_git or was_renamed:
            self.drop_repository_cache()
        if changed_git:
            if self.has_only_push_url_changed(old):
                self.clean_repo_link()
                if not self.is_repo_link:
                    self.clean_branches()
                    self.clean_push_url()
                    self.clean_push_branch_settings()
            else:
                self.clean_repo(
                    validate_worktree=not self.can_validate_repository_compatibility(
                        old
                    )
                )
        else:
            self.clean_branches()
            self.clean_push_branch_settings()

        # Template validation needs a writer only when it can create a file.
        repository_lock = self.repository.lock
        with (
            repository_lock
            if self.has_template() and self.intermediate
            else repository_lock.read()
        ):
            self.drop_template_store_cache()
            self._clean_checkout_files()

    def _clean_checkout_files(self) -> None:
        self.clean_template()

        # New language options
        self.clean_new_lang()

        # Get file matches
        try:
            matches = self.get_mask_matches(raise_on_timeout=True)
        except regex.error as error:
            # This will fail the field validation, but full_clean() does call clean() even with that
            raise ValidationError(
                gettext(
                    "Can not validate file matches due to invalid regular expression."
                )
            ) from error
        except FileMaskTimeoutError:
            raise
        except TimeoutError as error:
            report_error(
                "Component language regex validation timed out",
                project=self.project,
            )
            raise ValidationError(
                {
                    "language_regex": gettext(
                        "The regular expression is too complex and took too long to evaluate."
                    )
                }
            ) from error

        # Verify language codes
        self.clean_lang_codes(matches)

        # Try parsing files
        self.clean_files(matches)

    def get_template_filename(self) -> str | None:
        """Create absolute filename for template."""
        return self.get_validated_component_filename(self.template)

    def get_intermediate_filename(self) -> str | None:
        """Create absolute filename for intermediate."""
        return self.get_validated_component_filename(self.intermediate)

    def get_new_base_filename(self) -> str | None:
        """Create absolute filename for base file for new translations."""
        return self.get_validated_component_filename(self.new_base)

    def get_validated_component_filename(self, filename: str | None) -> str | None:
        """Create a validated absolute filename for a component-managed file."""
        if not filename:
            return None
        fullname = os.path.join(self.full_path, filename)
        # Throws an exception in case of error
        self.check_file_is_valid(fullname)
        return fullname

    def create_template_if_missing(self) -> None:
        """Create blank template in case intermediate language is enabled."""
        if not self.intermediate:
            return

        with self.repository.lock:
            fullname = self.get_template_filename()
            if (
                not self.is_valid_base_for_new()
                or os.path.exists(fullname)
                or not os.path.exists(self.get_intermediate_filename())
            ):
                return
            self.file_format_cls.add_language(
                fullname,
                self.source_language,
                self.get_new_base_filename(),
                file_format_params=self.file_format_params,
            )

            # Skip commit in case Component is not yet saved (called during validation)
            if not self.pk:
                return

            self.commit_files(
                template=self.effective_add_message,
                author="Weblate <noreply@weblate.org>",
                extra_context={
                    "translation": Translation(
                        filename=self.template,
                        language_code=self.source_language.code,
                        language=self.source_language,
                        component=self,
                        pk=-1,
                    )
                },
                files=[fullname],
            )

    def create_template_if_repository_updated(
        self, repository_update_succeeded: bool
    ) -> None:
        """Create blank template only when checkout is current."""
        if repository_update_succeeded:
            self.create_template_if_missing()

    def after_save(
        self,
        *,
        changed_git: bool,
        changed_setup: bool,
        changed_template: bool,
        changed_variant: bool,
        changed_enforced_checks: bool,
        skip_push: bool,
        create: bool,
        seed_source_component_id: int | None = None,
        copy_seed_addons: bool = False,
        seed_author: str | None = None,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.component_copy import (
            clone_component_addons,
            seed_component_from_source,
        )

        self.store_background_task()
        self.translations_progress = 0
        self.translations_count = 0
        self.progress_step(0)
        has_seed_source = create and seed_source_component_id is not None
        repository_update_succeeded = True
        # Configure git repo if there were changes
        if changed_git and (not create or not self.is_repo_link):
            # Bring VCS repo in sync with current model
            repository_update_succeeded = self.sync_git_repo(
                skip_push=skip_push,
                skip_commit=create,
                parse_after_update=True,
                raise_update_errors=create,
            )

        # Create template in case intermediate file is present
        self.create_template_if_repository_updated(repository_update_succeeded)

        # Rescan for possibly new translations if there were changes, needs to
        # be done after actual creating the object above
        was_change = False
        if has_seed_source:
            was_change = False
        elif changed_setup and repository_update_succeeded:
            was_change = self.create_translations(
                force=True, changed_template=changed_template
            )
        elif changed_git and repository_update_succeeded:
            was_change = self.create_translations()

        # Update variants (create_translation does this on change)
        if changed_variant and not was_change:
            self.update_variants()

        if has_seed_source:
            source_component = Component.objects.filter(
                pk=seed_source_component_id
            ).first()
            seeded = False
            if source_component is None:
                self.log_warning(
                    "source component %s is no longer available, falling back to discovery",
                    seed_source_component_id,
                )
            else:
                seeded = seed_component_from_source(
                    self,
                    source_component,
                    skip_push=skip_push,
                )
            if not seeded:
                was_change = self.create_seed_fallback_translations(
                    changed_setup=changed_setup,
                    changed_git=changed_git,
                    changed_template=changed_template,
                )
            if copy_seed_addons and source_component is not None:
                clone_component_addons(self, source_component)

        # Update changed enforced checks
        if changed_enforced_checks:
            self.update_enforced_checks()

        self.progress_step(100)
        self.translations_count = None

        # Invalidate stats on template change
        if changed_template:
            self.invalidate_cache()

        # Update alerts after stats update
        self.update_alerts()

        if self.linked_component:
            self.linked_component.update_alerts()

        # Make sure we create glossary
        if create and settings.CREATE_GLOSSARIES:
            self.create_glossary()

            # Make sure all languages are present
            self.schedule_sync_terminology()

            # Run automatically installed addons. They are run upon installation,
            # but there are no translations created at that point. This complements
            # installation in install_autoaddon.
            for addon in self.addons_cache.addons:
                # Skip addons installed elsewhere (repo/project wide)
                if addon.component_id != self.id:
                    continue
                self.log_debug("triggering add-on: %s", addon.name)
                addon.addon.post_configure_run()

    def create_seed_fallback_translations(
        self, *, changed_setup: bool, changed_git: bool, changed_template: bool
    ) -> bool:
        """Run normal translation discovery when seeded creation has no snapshot."""
        if changed_setup:
            return self.create_translations(
                force=True, changed_template=changed_template
            )
        if changed_git:
            return self.create_translations()
        return False

    def _scan_regex_variant_units(
        self, process_units: models.QuerySet[Unit, Unit]
    ) -> dict[str, tuple[list[int], bool]] | None:
        """Collect regex variant links before changing any existing links."""
        if not is_supported_variant_regex(self.variant_regex):
            self.log_warning("variant regex uses unsupported syntax")
            return None
        deadline = time.monotonic() + 5
        updates: dict[str, tuple[list[int], bool]] = {}

        try:
            with regex_query_budget_session():
                for unit_id, key, matches_key in iter_variant_keys(
                    process_units, self.variant_regex, deadline
                ):
                    if key not in updates:
                        updates[key] = ([], matches_key)
                    updates[key][0].append(unit_id)
        except (SearchBudgetExceededError, TimeoutError):
            report_error("Component variant regex timed out", project=self.project)
            self.log_warning("variant regex query timed out")
            return None
        return updates

    def update_variants(self, updated_units=None) -> None:
        all_units = Unit.objects.filter(translation__component=self)
        component_units = all_units.filter(variant=None)

        if updated_units is None:
            process_units = all_units.filter(
                Q(variant__isnull=True) | Q(variant__variant_regex__gt="")
            )
            updated_unit_id_hashes = set()
        else:
            process_units = updated_units
            updated_unit_id_hashes = {unit.id_hash for unit in updated_units}

        # Handle regex based variants
        if self.variant_regex:
            variant_updates = self._scan_regex_variant_units(process_units)
            if variant_updates is not None:
                self.variant_set.exclude(
                    variant_regex__in=("", self.variant_regex)
                ).delete()
                regex_links = all_units.filter(variant__variant_regex__gt="")
                if updated_units is not None:
                    regex_links = regex_links.filter(pk__in=updated_units.values("pk"))
                regex_links.update(variant=None)
                for key, (unit_ids, matches_key) in variant_updates.items():
                    variant = Variant.objects.filter(
                        key__md5=MD5(Value(key))
                    ).get_or_create(
                        key=key,
                        component=self,
                        variant_regex=self.variant_regex,
                        defaults={"regex_matches_key": matches_key},
                    )[0]
                    if variant.regex_matches_key != matches_key:
                        variant.regex_matches_key = matches_key
                        variant.save(update_fields=["regex_matches_key"])
                    # Update matching units
                    Unit.objects.filter(pk__in=unit_ids).update(variant=variant)
                    # Update variant links for keys
                    component_units.filter(context=variant.key).update(variant=variant)
        else:
            self.variant_set.exclude(variant_regex="").delete()

        # Update variant links
        for variant in self.variant_set.filter(variant_regex="").prefetch_related(
            "defining_units"
        ):
            defining_units = {unit.id_hash for unit in variant.defining_units.all()}
            if updated_unit_id_hashes and not updated_unit_id_hashes & defining_units:
                continue
            # Link based on source string or defining units
            component_units.filter(
                Q(source=variant.key) | Q(id_hash__in=defining_units)
            ).update(variant=variant)

        # Delete stale variant links
        self.variant_set.filter(variant_regex="", defining_units__isnull=True).delete()

    def _update_alerts(self) -> None:
        self._alerts_scheduled = False
        if defer_alert_update(self.pk):
            return
        # Flush alerts case, mostly needed for tests
        self.__dict__.pop("all_alerts", None)

        update_alerts(self)

        # Update libre checklist upon save on all components in a project
        if (
            settings.OFFER_HOSTING
            and self.project.billings
            and self.project.billing.is_libre
        ):
            for component in self.project.child_components:
                update_alerts(component, {"NoLibreConditions"})

    def update_alerts(self) -> None:
        if defer_alert_update(self.pk):
            return
        if self._alerts_scheduled:
            return

        self._alerts_scheduled = True
        transaction.on_commit(capture_change_origin(self._update_alerts))

    def get_ambiguous_translations(self):
        return self.translation_set.filter(language__code__in=AMBIGUOUS.keys())

    @property
    def count_pending_units(self):
        """Count of pending units."""
        return self._count_pending_units_helper(apply_filters=True)

    def _count_pending_units_helper(self, apply_filters: bool):
        queryset = PendingUnitChange.objects.for_component(
            self, apply_filters=apply_filters
        )
        return queryset.distinct("unit_id").count()

    @property
    def count_repo_missing(self):
        try:
            return self.repository.count_missing()
        except RepositoryError as error:
            report_error(
                "Could not check if merge is needed",
                project=self.project,
                skip_error_reporting=not settings.DEBUG,
            )
            self.add_alert("MergeFailure", **self.get_repository_alert_details(error))
            return 0

    def _get_count_repo_outgoing(self, retry: bool = True):
        try:
            return self.repository.count_outgoing()
        except RepositoryError as error:
            error_text = self.error_text(error)
            if retry and should_auto_add_ssh_host_key(error_text):
                self.add_ssh_host_key()
                return self._get_count_repo_outgoing(retry=False)
            report_error(
                "Could not check if push is needed",
                project=self.project,
                skip_error_reporting=not settings.DEBUG,
            )
            self.add_alert("PushFailure", **self.get_repository_alert_details(error))
            return 0

    @property
    def count_repo_outgoing(self):
        return self._get_count_repo_outgoing()

    @property
    def count_push_branch_outgoing(self):
        try:
            return len(self.repository.get_push_revisions(self.push_branch))
        except RepositoryError:
            # We silently ignore this error as push branch might not be existing if not needed
            pass
        return self.count_repo_outgoing

    def needs_commit(self) -> bool:
        """Check whether there are some not committed changes."""
        return self.count_pending_units > 0

    def repo_needs_merge(self) -> bool:
        """Check for unmerged commits from remote repository."""
        return self.count_repo_missing > 0

    def repo_needs_push(self, retry: bool = True):
        """Check for something to push to remote repository."""
        try:
            return self.repository.needs_push(self.push_branch)
        except RepositoryError as error:
            error_text = self.error_text(error)
            if retry and should_auto_add_ssh_host_key(error_text):
                self.add_ssh_host_key()
                return self.repo_needs_push(retry=False)
            report_error(
                "Could not check if push is needed",
                project=self.project,
                skip_error_reporting=not settings.DEBUG,
            )
            self.add_alert("PushFailure", **self.get_repository_alert_details(error))
            return False

    @property
    def file_format_name(self) -> StrOrPromise:
        return self.file_format_cls.name

    @property
    def file_format_can_edit_base(self) -> bool:
        return self.file_format_cls.can_edit_base

    @property
    def file_format_create_style(self) -> str:
        return self.file_format_cls.create_style

    @cached_property
    def file_format_flags(self) -> Flags:
        return Flags(self.file_format_cls.check_flags)

    @cached_property
    def file_format_cls(self) -> type[TranslationFormat]:
        """Return file format object."""
        return FILE_FORMATS[self.file_format]

    def has_template(self) -> bool:
        """Return true if component is using template for translation."""
        monolingual = self.file_format_cls.monolingual
        return (monolingual or monolingual is None) and bool(self.template)

    def drop_template_store_cache(self) -> None:
        if "template_store" in self.__dict__:
            del self.__dict__["template_store"]
        if "intermediate_store" in self.__dict__:
            del self.__dict__["intermediate_store"]

    def drop_repository_cache(self) -> None:
        repository = self.__dict__.pop("repository", None)
        if repository is not None and repository.lock.is_locked:
            self.__dict__["repository"] = self.build_repository(
                lock_override=repository.lock
            )

    def drop_addons_cache(self) -> None:
        if "addons_cache" in self.__dict__:
            del self.__dict__["addons_cache"]

    def drop_key_filter_cache(self) -> None:
        """Invalidate the cached value of key_filter."""
        if "key_filter_re" in self.__dict__:
            del self.__dict__["key_filter_re"]

    def drop_file_format_cache(self) -> None:
        self.__dict__.pop("file_format_cls", None)

    def load_intermediate_store(self) -> TranslationFormat:
        """Load translate-toolkit store for intermediate."""
        store = self.file_format_cls(  # pylint: disable=too-many-function-args,unexpected-keyword-arg
            self.get_intermediate_filename(),
            language_code=self.source_language.code,
            source_language=self.source_language.code,
            file_format_params=self.file_format_params,
            repo_temp_dir=self.repository.get_repo_temp_dir(create=False),
            file_validator=self.check_file_is_valid,
        )
        store.check_valid()
        return store

    @cached_property
    def intermediate_store(self) -> TranslationFormat | None:
        """Get translate-toolkit store for intermediate."""
        # Do we need template?
        if not self.has_template():
            return None

        try:
            return self.load_intermediate_store()
        except Exception as exc:
            self.handle_parse_error(exc, filename=self.intermediate)
            return None

    def load_template_store(self, fileobj: BinaryIO | None = None) -> TranslationFormat:
        """Load translate-toolkit store for template."""
        with self.start_tracing_span("load_template_store"):
            store = self.file_format_cls(  # pylint: disable=too-many-function-args,unexpected-keyword-arg
                fileobj or self.get_template_filename(),
                language_code=self.source_language.code,
                source_language=self.source_language.code,
                is_template=True,
                file_format_params=self.file_format_params,
                repo_temp_dir=self.repository.get_repo_temp_dir(create=False),
                file_validator=self.check_file_is_valid,
            )
            store.check_valid()
            return store

    @cached_property
    def template_store(self) -> TranslationFormat | None:
        """Get translate-toolkit store for template."""
        # Do we need template?
        if not self.has_template():
            return None

        try:
            return self.load_template_store()
        except Exception as error:
            if not is_expected_parse_error(error):
                report_error("Template parse error", project=self.project)
            self.handle_parse_error(error, filename=self.template)
            return None

    def uses_project_setting(self, field: str) -> bool:
        """Return whether a component setting is inherited from the project."""
        return field in INHERITABLE_COMPONENT_SETTINGS and getattr(
            self, get_inherit_field_name(field), False
        )

    @overload
    def get_effective_setting(self, field: InheritableStringSetting) -> str: ...

    @overload
    def get_effective_setting(
        self, field: InheritableLanguageSetting
    ) -> Language | None: ...

    @overload
    def get_effective_setting(self, field: InheritableListSetting) -> list[str]: ...

    @overload
    def get_effective_setting(
        self, field: str
    ) -> str | Language | list[str] | None: ...

    def get_effective_setting(self, field: str) -> str | Language | list[str] | None:
        """Return setting value after applying parent inheritance."""
        if self.uses_project_setting(field):
            category = self.category
            if category is not None:
                return category.get_effective_setting(field)
            return self.project.get_effective_setting(field)
        return getattr(self, field)

    def get_effective_setting_owner(self, field: str):
        """Return object owning the effective setting value."""
        if self.uses_project_setting(field):
            category = self.category
            if category is not None:
                return category.get_effective_setting_owner(field)
            return self.project.get_effective_setting_owner(field)
        return self

    @property
    def effective_license(self) -> str:
        return self.get_effective_setting("license")

    @property
    def effective_agreement(self) -> str:
        return self.get_effective_setting("agreement")

    @property
    def effective_new_lang(self) -> str:
        return self.get_effective_setting("new_lang")

    @property
    def effective_language_code_style(self) -> str:
        return self.get_effective_setting("language_code_style")

    @property
    def effective_secondary_language(self) -> Language | None:
        return self.get_effective_setting("secondary_language")

    @property
    def effective_enforced_checks(self) -> list[str]:
        return cast("list[str]", self.get_effective_setting("enforced_checks"))

    @property
    def effective_commit_message(self) -> str:
        return self.get_effective_setting("commit_message")

    @property
    def effective_add_message(self) -> str:
        return self.get_effective_setting("add_message")

    @property
    def effective_delete_message(self) -> str:
        return self.get_effective_setting("delete_message")

    @property
    def effective_merge_message(self) -> str:
        return self.get_effective_setting("merge_message")

    @property
    def effective_addon_message(self) -> str:
        return self.get_effective_setting("addon_message")

    @property
    def effective_pull_message(self) -> str:
        return self.get_effective_setting("pull_message")

    @cached_property
    def all_flags(self):
        """Return parsed list of flags."""
        category = self.category
        if category is not None:
            parent_flags = category.effective_check_flags
        else:
            parent_flags = self.project.effective_check_flags
        return Flags(
            parent_flags,
            self.file_format_flags,
            self.check_flags,
        )

    @property
    def is_multivalue(self):
        return self.file_format_cls.has_multiple_strings

    def get_new_language_action(
        self,
        user: User | None,
        language: Language | None = None,
        *,
        existing_language_ids: set[int] | None = None,
    ) -> str:
        """Resolve creation policy, optionally using a bulk operation's snapshot."""
        mode = self.effective_new_lang
        # Preserve the existing CLI/add-on and component administrator exceptions.
        if (
            mode == "add"
            or user is None
            or (user.is_bot and user.username.startswith("addon:"))
            or user.has_perm("component.edit", self)
        ):
            return "add"
        if mode != "existing":
            return mode
        # Without a selected language, report general creation capability.
        if language is None:
            return "add"
        if existing_language_ids is None:
            existing_language_ids = self.project.get_existing_target_language_ids()
        return "add" if language.pk in existing_language_ids else "contact"

    def can_add_new_language(
        self,
        user: User | None,
        fast: bool = False,
        *,
        language: Language | None = None,
        existing_language_ids: set[int] | None = None,
    ):
        """
        Check if a new language can be added.

        Generic users can add only if configured, in other situations it works if there
        is valid new base.
        """
        self.new_lang_error_message = gettext("Could not add new translation file.")
        if (
            self.get_new_language_action(
                user, language, existing_language_ids=existing_language_ids
            )
            != "add"
        ):
            self.new_lang_error_message = gettext(
                "You do not have permissions to add new translation file."
            )
            return False

        # The fast check only inspects path metadata.
        with nullcontext() if fast else self.repository.lock.read():
            # Check if template can be parsed
            if template_filename := self.get_template_filename():
                if not os.path.exists(template_filename):
                    self.new_lang_error_message = gettext(
                        "The monolingual base language file is invalid."
                    )
                    return False
                if not fast:
                    try:
                        self.drop_template_store_cache()
                        self.template_store.check_valid()
                    except (FileParseError, ValueError):
                        self.new_lang_error_message = gettext(
                            "The monolingual base language file is invalid."
                        )
                        return False

            self.new_lang_error_message = gettext(
                "The template for new translations is invalid."
            )
            if self.new_base and not os.path.exists(self.get_new_base_filename()):
                return False
            return self.is_valid_base_for_new(fast=fast)

    def can_restore_missing_translation_file(self) -> bool:
        """Check whether reset/reapply can recreate a missing language file."""
        # Reset/reapply is already authorized by ``vcs.reset``. Missing-file recovery
        # is part of that maintenance operation, so it must not depend on the
        # regular add-language policy or user-specific overrides.
        if (
            not self.effective_repo_component.is_repo_local
            or not self.file_format_cls.can_add_unit
        ):
            return self.can_add_new_language(None)

        self.new_lang_error_message = gettext(
            "The template for new translations is invalid."
        )
        template = self.get_template_filename()
        base = self.get_new_base_filename()
        if base and not os.path.exists(base):
            # The source template is restored before target files below.
            if base != template:
                return False
            base = None
        if (
            template
            and not os.path.exists(template)
            and not self.file_format_cls.is_valid_base_for_new(
                "",
                True,
                file_format_params=self.file_format_params,
                file_validator=self.check_file_is_valid,
            )
        ):
            return False
        return self.file_format_cls.is_valid_base_for_new(
            base or "",
            self.has_template(),
            file_format_params=self.file_format_params,
            file_validator=self.check_file_is_valid,
        )

    def format_new_language_code(self, language):
        # Language code used for file
        code = self.file_format_cls.get_language_code(
            language.code, self.effective_language_code_style
        )

        # Apply language aliases
        language_aliases = {v: k for k, v in self.project.language_aliases_dict.items()}
        if code in language_aliases:
            code = language_aliases[code]
        return code

    def validate_new_language_template(self) -> None:
        """Reload and validate the template after obtaining the repository lock."""
        if template_filename := self.get_template_filename():
            if not os.path.exists(template_filename):
                msg = "Missing template file."
                raise ValidationError(msg)
            template_store = self.template_store
            if template_store is None:
                msg = "Invalid template file."
                raise ValidationError(msg)
            template_store.check_valid()

    @transaction.atomic
    def add_new_language(
        self,
        language: Language,
        request: AuthenticatedHttpRequest | None,
        send_signal: bool = True,
        create_translations: bool = True,
        show_messages: bool = True,
        *,
        existing_language_ids: set[int] | None = None,
    ) -> Translation | None:
        """Create new language file."""

        def fail_message(message: StrOrPromise) -> None:
            if show_messages:
                messages.error(request, message)

        if not self.can_add_new_language(
            request.user if request else None,
            language=language,
            existing_language_ids=existing_language_ids,
        ):
            fail_message(cast("str", self.new_lang_error_message))
            return None

        file_format = self.file_format_cls

        # Language code used for file
        code = self.format_new_language_code(language)

        # Check if resulting language is not present
        mapped_lang = Language.objects.fuzzy_get_strict(
            code=self.get_language_alias(code)
        )
        if mapped_lang is None or mapped_lang != language:
            fail_message(
                gettext(
                    "The given language maps to a different language. Check language aliases settings."
                )
            )
            return None

        if language == self.source_language:
            fail_message(gettext("The given language is used as a source language."))
            return None

        if self.translation_set.filter(language=language).exists():
            fail_message(gettext("The given language already exists."))
            return None

        # Check if language code is valid
        try:
            language_match = regex_match(self.language_regex, code)
        except TimeoutError:
            report_error("Component language filter timed out", project=self.project)
            fail_message(gettext("The language filter timed out."))
            return None
        if language_match is None:
            fail_message(
                gettext("The given language is filtered by the language filter.")
            )
            return None

        filename = file_format.get_language_filename(self.filemask, code)
        fullname = os.path.join(self.full_path, filename)

        with self.repository.lock:
            self.ensure_local_repository()
            # The checkout may have changed while the preflight check waited.
            self.drop_template_store_cache()
            if create_translations:
                self.commit_pending("add language", None)

            try:
                # An update may have replaced the base while we waited for the lock.
                self.validate_new_language_template()
                base_filename = self.get_new_base_filename()
                self.check_file_is_valid(fullname)
            except (ValidationError, FileParseError, ValueError):
                fail_message(gettext("Could not add new translation file."))
                return None

            # Never register an existing file as a new translation. It might be
            # the monolingual template or an intermediate file at this path.
            if os.path.lexists(fullname):
                fail_message(gettext("Translation file already exists!"))
                return None

            # Create or get translation object
            translation, created = self.translation_set.get_or_create(
                language=language,
                defaults={
                    "plural": language.plural,
                    "filename": filename,
                    "language_code": code,
                },
            )
            # Make it clear that there is no change for the newly created translation
            # to avoid expensive last change lookup in stats while committing changes.
            if created:
                Change.store_last_change(translation, None)

            # Create the file
            file_format.add_language(
                fullname,
                language,
                base_filename,
                file_format_params=self.file_format_params,
            )
            if send_signal:
                translation_post_add.send(
                    sender=self.__class__, translation=translation
                )
            translation.git_commit(
                request.user if request else None,
                request.user.get_author_name()
                if request
                else "Weblate <noreply@weblate.org>",
                template=self.effective_add_message,
                store_hash=False,
                log_author=request.user if request else None,
            )

        # Trigger parsing of the newly added file
        if create_translations:
            # Forced scanning is needed in case adding file does not trigger commit,
            # for example when adding appstore metadata which only creates directory.
            self.create_translations(
                request=request,
                force_scan=True,
                langs=[translation.language_code],
            )
            if show_messages:
                messages.info(
                    request,
                    gettext("The translation will be updated in the background."),
                )

        # Delete no matches alert as we have just added the file
        self.delete_alert("NoMaskMatches")

        return translation

    def restore_missing_translation_file(
        self,
        translation: Translation,
        *,
        user: User | None = None,
        skip_push: bool = False,
        signals: bool = True,
        send_post_add_signal: bool = True,
    ) -> None:
        """Restore a missing translation file using the new-language template."""
        with self.repository.lock:
            fullname = translation.get_filename()
            if fullname is None:
                msg = "Attempt to restore translation without a filename."
                raise ValueError(msg)
            self._restore_missing_translation_file(
                translation=translation,
                fullname=fullname,
                user=user,
                skip_push=skip_push,
                signals=signals,
                send_post_add_signal=send_post_add_signal,
            )

    def _restore_missing_translation_file(
        self,
        *,
        translation: Translation,
        fullname: str,
        user: User | None,
        skip_push: bool,
        signals: bool,
        send_post_add_signal: bool,
    ) -> None:
        if os.path.exists(fullname):
            return

        base = self.get_new_base_filename() or ""
        if self.effective_repo_component.is_repo_local and translation.is_template:
            base = ""
        self.file_format_cls.add_language(
            fullname,
            translation.language,
            base,
            file_format_params=self.file_format_params,
        )
        translation.drop_store_cache()
        if send_post_add_signal:
            translation_post_add.send(sender=self.__class__, translation=translation)
        translation.git_commit(
            user,
            user.get_author_name() if user else "Weblate <noreply@weblate.org>",
            skip_push=skip_push,
            signals=signals,
            template=self.effective_add_message,
            store_hash=False,
            log_author=user,
        )

        # Delete no matches alert as we have just recreated the file
        self.delete_alert("NoMaskMatches")

    @transaction.atomic
    def do_lock(self, user: User | None, lock: bool = True, auto: bool = False) -> None:
        """Lock or unlock component."""
        locked_component = Component.objects.get_for_update(pk=self.pk)
        if locked_component.locked == lock:
            self.locked = lock
            return

        self.locked = lock
        # We avoid save here because it has unwanted side effects
        Component.objects.filter(pk=self.pk).update(locked=lock)
        change = self.get_lock_change(user=user, lock=lock, auto=auto)
        change.save()

    def get_lock_change(
        self, *, user: User | None, lock: bool = True, auto: bool = False
    ) -> Change:
        change = Change(
            component=self,
            user=user or self.get_repository_maintenance_user(),
            action=ActionEvents.LOCK if lock else ActionEvents.UNLOCK,
            details={"auto": auto},
        )
        if lock and not auto:
            self.queue_commit_pending("lock", user_id=user.id if user else None)
        return change

    @cached_property
    def libre_license(self) -> bool:
        return is_libre(self.effective_license)

    @cached_property
    def license_url(self) -> str:
        return get_license_url(self.effective_license)

    def get_license_display(self) -> str:  # type: ignore[no-redef]
        # Override Django implementation as that rebuilds the dict every time
        return get_license_name(self.effective_license)

    def post_create(self, user: User, *, origin: str) -> None:
        self.change_set.create(
            action=ActionEvents.CREATE_COMPONENT,
            user=user,
            author=user,
            details={"origin": origin},
        )

    @property
    def context_label(self):
        if self.file_format in {"po", "po-mono", "tbx"}:
            # Translators: Translation context for Gettext
            return gettext("Context")
        # Translators: Translation key for monolingual translations
        return pgettext("Translation key", "Key")

    @cached_property
    def addons_cache(self) -> AddonCache:
        # ruff: ignore[import-outside-top-level]
        from weblate.addons.models import Addon

        # Use prefetch_for_components to populate the cache
        Addon.objects.prefetch_for_components([self])
        # Return the cache that was populated
        return self.__dict__["addons_cache"]

    def get_addon(self, name: str) -> Addon | None:
        return self.addons_cache.lookup.get(name)

    def schedule_sync_terminology(self) -> None:
        """Trigger terminology sync in the background."""
        # ruff: ignore[import-outside-top-level]
        from weblate.glossary.tasks import sync_glossary_languages, sync_terminology

        if settings.CELERY_TASK_ALWAYS_EAGER:
            # Execute directly to avoid locking issues
            if self.is_glossary:
                sync_terminology(self.pk, component=self)
            else:
                for glossary in self.project.glossaries:
                    sync_glossary_languages(glossary.pk, component=glossary)
        elif not self._glossary_sync_scheduled:
            self._glossary_sync_scheduled = True
            transaction.on_commit(
                capture_change_origin(self._schedule_sync_terminology)
            )

    def _schedule_sync_terminology(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.glossary.tasks import sync_glossary_languages, sync_terminology

        if self.is_glossary:
            sync_terminology.delay_on_commit(self.pk)
        else:
            for glossary in self.project.glossaries:
                sync_glossary_languages.delay_on_commit(glossary.pk)
        self._glossary_sync_scheduled = False

    def get_unused_enforcements(self) -> Iterable[dict | BaseCheck]:
        for current in self.effective_enforced_checks:
            try:
                check = CHECKS[current]
            except KeyError:
                yield {"name": current, "notsupported": True}
                continue
            # Check is always enabled
            if not check.default_disabled:
                continue
            flag = check.enable_string
            # Enabled on component level
            if flag in self.all_flags:
                continue
            # Enabled on translation level
            if self.translation_set.filter(check_flags__contains=flag).exists():
                continue
            # Enabled on unit level
            if Unit.objects.filter(
                Q(flags__contains=flag) | Q(extra_flags__contains=flag)
            ).exists():
                continue
            yield check

    def get_language_alias(self, code):
        if code in self.project.language_aliases_dict:
            return self.project.language_aliases_dict[code]
        if code in {"source", "src", "default"}:
            return self.source_language.code
        return code

    @property
    def get_add_label(self):
        if self.is_glossary:
            return gettext("Add term to glossary")
        return gettext("Add new translation string")

    def suggest_repo_link(self):
        if self.is_repo_link or self.is_repo_local:
            return None

        same_repo = self.project.component_set.filter(
            repo=self.repo, vcs=self.vcs, branch=self.branch
        )
        if self.push:
            same_repo = same_repo.filter(push=self.push)
        try:
            return same_repo[0].get_repo_link_url()
        except IndexError:
            return None

    def get_conflicting_setup_components(self) -> ComponentQuerySet:
        config = self.get_conflicting_repository_setup_config()
        if config is None:
            return Component.objects.none()

        push, push_branch, pulls_from_push_branch = config

        conflicts = (
            Component.objects.filter(
                push=push,
                vcs__in=VCS_REGISTRY.git_based,
                linked_component__isnull=True,
            )
            .exclude(pk=self.pk)
            .exclude(vcs="local")
            .filter(Q(push_branch=push_branch) | Q(push_branch="", branch=push_branch))
        )
        if pulls_from_push_branch:
            conflicts = conflicts.exclude(
                Q(push_branch="") | Q(push_branch=F("branch"))
            )
        return conflicts

    def get_conflicting_repository_setup_config(
        self, old_settings: OldComponentSettings | None = None
    ) -> tuple[str, str, bool] | None:
        if old_settings is None:
            push = self.push
            push_branch = self.push_branch
            branch = self.branch
            repo = self.repo
            vcs = self.vcs
        else:
            push = old_settings["push"]
            push_branch = old_settings["push_branch"]
            branch = old_settings["branch"]
            repo = old_settings["repo"]
            vcs = old_settings["vcs"]

        if (
            vcs not in VCS_REGISTRY.git_based
            or vcs == "local"
            or not push
            or is_repo_link(repo)
        ):
            return None
        push_branch = push_branch or branch
        if not push_branch:
            return None
        return (push, push_branch, push_branch == branch)

    def get_conflicting_repository_setup_configs(
        self,
    ) -> set[tuple[str, str, bool]]:
        return {
            config
            for config in (
                self.get_conflicting_repository_setup_config(
                    old_settings=self.old_component_settings
                ),
                self.get_conflicting_repository_setup_config(),
            )
            if config is not None
        }

    def has_conflicting_repository_setup_changed(self) -> bool:
        return (
            self.get_conflicting_repository_setup_config(
                old_settings=self.old_component_settings
            )
            != self.get_conflicting_repository_setup_config()
        )

    def cleanup_conflicting_repository_setup_alerts(
        self, cleanup_configs: set[tuple[str, str, bool]] | None = None
    ) -> None:
        if cleanup_configs is None:
            cleanup_configs = self.get_conflicting_repository_setup_configs()

        for push, push_branch, _pulls_from_push_branch in cleanup_configs:
            matching = list(
                Component.objects.filter(
                    push=push,
                    vcs__in=VCS_REGISTRY.git_based,
                    linked_component__isnull=True,
                )
                .exclude(pk=self.pk)
                .exclude(vcs="local")
                .filter(
                    Q(push_branch=push_branch) | Q(push_branch="", branch=push_branch)
                )
                .values_list("id", "push_branch", "branch")
            )
            component_ids = [component_id for component_id, _, _ in matching]
            unsafe_count = sum(
                1
                for _, component_push_branch, component_branch in matching
                if component_push_branch and component_push_branch != component_branch
            )
            if unsafe_count == 0 or len(matching) == 1:
                stale_component_ids = component_ids
            else:
                stale_component_ids = []
            if stale_component_ids:
                Alert.objects.filter(
                    name="ConflictingRepositorySetup",
                    component_id__in=stale_component_ids,
                ).delete()

    @cached_property
    def enable_review(self):
        return self.project.enable_review

    @property
    def update_checks_key(self) -> str:
        return f"component-update-checks-{self.pk}"

    def schedule_update_checks(self, update_state: bool = False) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import update_checks

        update_token = get_random_identifier()
        cache.set(self.update_checks_key, update_token)
        update_checks.delay_on_commit(self.pk, update_token, update_state=update_state)

    @property
    def all_repo_components(self) -> list[Component]:
        if self.linked_component:
            return [self.linked_component]
        return [self]

    def start_tracing_span(self, op: str):
        return start_span(op=op, name=self.full_slug)

    @cached_property
    def key_filter_re(self) -> regex.Pattern:
        """Provide the cached version of key_filter."""
        return compile_regex(self.key_filter)

    def repository_status(self) -> str:
        try:
            return self.repository.status()
        except RepositoryError as error:
            return f"{gettext('Could not get repository status!')}\n\n{error}"

    @source_operation_method
    def update_enforced_checks(self) -> None:
        from weblate.checks.tasks import (  # ruff: ignore[import-outside-top-level]
            PROPAGATED_CHECK_REFRESH_BATCH_SIZE,
            coalesce_pending_propagated_check_refreshes,
        )

        effective = self.get_effective_setting("enforced_checks")
        units = Unit.objects.filter(
            check__name__in=effective,
            translation__component=self,
            state__in=(STATE_TRANSLATED, STATE_APPROVED),
        )

        locked_units = units.select_for_update()
        if "source_issue" in effective:
            locked_units = locked_units.prefetch_all_checks()
        for batch in batched(locked_units, PROPAGATED_CHECK_REFRESH_BATCH_SIZE):
            with coalesce_pending_propagated_check_refreshes():
                for unit in batch:
                    unit.translate(
                        self.get_update_user(None),
                        unit.get_target_plurals(),
                        unit.state_with_enforced_checks(unit.state, effective)
                        if "source_issue" in effective
                        else STATE_NEEDS_REWRITING,
                        change_action=ActionEvents.ENFORCED_CHECK,
                        propagate=False,
                    )

    @cached_property
    def api_slug(self):
        return "%252F".join(self.get_url_path()[1:])

    def get_all_available_languages(self) -> LanguageQuerySet:
        return Language.objects.exclude(
            Q(translation__component=self) | Q(component=self)
        )

    def check_file_is_valid(self, filename: str) -> str:
        # This might throw an exception in case of invalid link
        try:
            self.repository.resolve_symlinks(filename)
        except RepositoryRestrictedPathError as error:
            raise ValidationError(
                gettext("File path is in a restricted location in the repository.")
            ) from error
        except RepositorySymlinkError as error:
            raise ValidationError(
                gettext("Invalid symbolic link in a repository.")
            ) from error
        return filename


@receiver(post_save, sender=ComponentLink)
@receiver(post_delete, sender=ComponentLink)
@disable_for_loaddata
def change_component_link(sender, instance, **kwargs) -> None:
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Project

    with suppress(Project.DoesNotExist):
        project = Project.objects.get(pk=instance.project_id)
        transaction.on_commit(capture_change_origin(project.invalidate_glossary_cache))
