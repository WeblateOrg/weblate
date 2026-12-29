# Copyright © Michal Čihař <michal@weblate.org>
# SPDX-FileCopyrightText: 2025 Javier Pérez <jdbp@protonmail.com>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os.path
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, TypedDict, cast
from urllib.parse import unquote
from uuid import UUID

from celery.result import AsyncResult
from django.conf import settings
from django.contrib.messages import get_messages
from django.core.exceptions import (
    PermissionDenied,
)
from django.core.exceptions import (
    ValidationError as DjangoValidationError,
)
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    IntegrityError,
    router,
    transaction,
)
from django.db.models import (
    BigIntegerField,
    Case,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Value,
    When,
)
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.cache import add_never_cache_headers
from django.utils.datastructures import MultiValueDictKeyError
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.utils.translation import gettext, gettext_lazy
from django_filters import rest_framework as filters
from drf_spectacular.serializers import PolymorphicProxySerializerExtension
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from drf_standardized_errors.handler import ExceptionHandler
from drf_standardized_errors.openapi_serializers import ErrorResponse403Serializer
from rest_framework import parsers, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.fields import empty
from rest_framework.mixins import CreateModelMixin, DestroyModelMixin, UpdateModelMixin
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.reverse import reverse
from rest_framework.settings import api_settings
from rest_framework.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_202_ACCEPTED,
    HTTP_204_NO_CONTENT,
    HTTP_304_NOT_MODIFIED,
    HTTP_400_BAD_REQUEST,
    HTTP_403_FORBIDDEN,
    HTTP_409_CONFLICT,
    HTTP_423_LOCKED,
    HTTP_500_INTERNAL_SERVER_ERROR,
)
from rest_framework.utils import formatting
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSet

from weblate.accounts.inactivity import account_expiry_days
from weblate.accounts.models import Subscription
from weblate.accounts.utils import remove_user
from weblate.accounts.visibility import (
    can_browse_users,
    can_manage_users,
    can_view_contributor,
    check_profile_access,
    contributor_translations,
    filter_contributor_changes,
    is_resource_bounded,
)
from weblate.addons.models import Addon
from weblate.api.metrics import get_server_metrics_data, get_server_openmetrics_data
from weblate.api.mixins import SensitiveSessionVerificationMixin
from weblate.api.pagination import LargePagination
from weblate.api.parsers import TranslationFileMultiPartParser
from weblate.api.serializers import (
    ActivitySerializer,
    AddonSerializer,
    AnnouncementSerializer,
    AutomationExecutionRequestSerializer,
    AutomationPreviewRequestSerializer,
    AutoTranslateBackgroundSerializer,
    AutoTranslateRequestSerializer,
    AutoTranslateResponseSerializer,
    BackgroundRequestSerializer,
    BackupSerializer,
    BasicUserSerializer,
    BilingualSourceUnitSerializer,
    BilingualUnitSerializer,
    BooleanResultSerializer,
    CategorySerializer,
    ChangeSerializer,
    CommentSerializer,
    ComponentCreateMultipartRequestSerializer,
    ComponentCreateRequestSerializer,
    ComponentLinkRequestSerializer,
    ComponentListSerializer,
    ComponentSerializer,
    ComponentTranslationSerializer,
    ErrorResponse423Serializer,
    FullUserSerializer,
    GroupSerializer,
    LabelSerializer,
    LanguageSerializer,
    LanguageUpdateSerializer,
    LockRequestSerializer,
    LockSerializer,
    MemoryLookupQuerySerializer,
    MemoryLookupRequestSerializer,
    MemoryLookupResultSerializer,
    MemorySerializer,
    MetricsSerializer,
    MonolingualUnitSerializer,
    NotificationSerializer,
    ProjectComponentSerializer,
    ProjectLockSerializer,
    ProjectSerializer,
    RepoRequestSerializer,
    ReportCreateSerializer,
    ReportListQuerySerializer,
    ReportListSerializer,
    ReportSerializer,
    RepositoryOperationSerializer,
    RepositorySerializer,
    RoleSerializer,
    SavedSearchSerializer,
    ScopedReportCreateSerializer,
    ScreenshotCreateRequestSerializer,
    ScreenshotCreateSerializer,
    ScreenshotFileSerializer,
    ScreenshotSerializer,
    SearchResultSerializer,
    SelfUserSerializer,
    StatisticsSerializer,
    SuggestionAcceptRequestSerializer,
    SuggestionDeleteRequestSerializer,
    SuggestionSerializer,
    SuggestionVoteRequestSerializer,
    SuggestionVoteResultSerializer,
    TaskSerializer,
    TranslationCreateSerializer,
    TranslationSerializer,
    UnitScreenshotAssociationSerializer,
    UnitSerializer,
    UnitSourceSerializer,
    UnitWriteSerializer,
    UploadRequestSerializer,
    UploadResultSerializer,
    UserStatisticsSerializer,
    UserUpdateRequestSerializer,
    WorkflowSettingSerializer,
    get_reverse_kwargs,
)
from weblate.api.tasks import (
    create_component_translation,
    create_translation,
    remove_translation,
)
from weblate.auth.audit import audit_team_changes, log_team_changes
from weblate.auth.models import Group, Role, TeamMembership, User
from weblate.auth.permissions import (
    REPOSITORY_PERMISSIONS,
    ProjectRepositorySelection,
    filter_accessible_repository_components,
    get_project_repository_selection,
)
from weblate.auth.results import PermissionResult
from weblate.auth.utils import (
    validate_admin_team_assignment,
    validate_team_assignable_user,
)
from weblate.formats.models import EXPORTERS
from weblate.lang.forms import validate_language_code
from weblate.lang.models import Language
from weblate.machinery.api import InstallationSerializer
from weblate.machinery.base import MACHINERY_DEFAULT_THRESHOLD
from weblate.machinery.models import MachineryInstallation
from weblate.memory.models import Memory, MemoryQuerySet, MemoryScope
from weblate.metrics.models import Metric
from weblate.metrics.wrapper import MetricsWrapper
from weblate.screenshots.models import Screenshot
from weblate.trans.actions import ActionEvents
from weblate.trans.autotranslate import AutoTranslate, check_auto_translate_permission
from weblate.trans.backups import list_backups
from weblate.trans.defines import CATEGORY_DEPTH
from weblate.trans.exceptions import (
    FailedCommitError,
    FileParseError,
    PluralFormsMismatchError,
)
from weblate.trans.forms import AutoForm
from weblate.trans.mixins import RepositoryStorageMoveError
from weblate.trans.models import (
    Announcement,
    Category,
    Change,
    Component,
    ComponentLink,
    ComponentList,
    Label,
    PendingUnitChange,
    Project,
    Report,
    SavedSearch,
    Suggestion,
    SuggestionAddResult,
    Unit,
    WorkflowSetting,
)
from weblate.trans.models.project import ProjectQuerySet, prefetch_project_flags
from weblate.trans.models.source import source_project_gate
from weblate.trans.models.translation import Translation, TranslationQuerySet
from weblate.trans.repository import (
    RepositoryOperation,
    RepositoryOperationConflictError,
    can_access_repository_operation_task,
    get_repository_components,
    queue_repository_operation,
    reserve_repository_operation,
)
from weblate.trans.repository_context import defer_repository_background_tasks
from weblate.trans.tasks import (
    auto_translate,
    category_removal,
    component_removal,
    create_project_backup,
    generate_report,
    project_removal,
    validate_category_removal,
    validate_component_removal,
    validate_project_removal,
)
from weblate.trans.uploads import queue_translation_upload
from weblate.trans.util import get_upload_error_message
from weblate.trans.validators import TranslationTextTooLongError
from weblate.trans.views.files import (
    can_download_auxiliary_file,
    download_multi,
    get_download_components,
    prepare_download_scope,
)
from weblate.trans.views.reports import get_report_scope_values, render_report_data
from weblate.trans.views.settings import locked_category_settings, locked_for_rename
from weblate.trans.workspace_move import get_project_move_plan_error
from weblate.utils.celery import (
    get_task_metadata,
    get_task_progress,
    sanitize_task_result,
    store_task_metadata,
)
from weblate.utils.docs import get_doc_url
from weblate.utils.errors import report_error
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.messages import store_task_completion_message
from weblate.utils.responses import IncrementalFileResponse
from weblate.utils.search import SearchQueryError, parse_query
from weblate.utils.search_budget import SearchBudgetExceededError
from weblate.utils.similarity import Comparer
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_TRANSLATED,
)
from weblate.utils.stats import (
    ProjectLanguage,
    iter_prefetch_stats,
    prefetch_stats,
)
from weblate.utils.task_log import get_visible_task_log
from weblate.utils.views import (
    download_translation_file,
    snapshot_file_response,
    zip_download,
)
from weblate.vcs.base import RepositoryTemplateError
from weblate.workspaces.models import Workspace

from .renderers import (
    FlatJsonRenderer,
    OpenMetricsMetric,
    OpenMetricsRenderer,
    OpenMetricsSample,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from django.db.models import Model
    from django.http import HttpResponse
    from django.http.response import HttpResponseBase
    from rest_framework.request import Request

    from weblate.api.serializers import NewUnitSerializer
    from weblate.auth.models import AuthenticatedHttpRequest

    class AuthenticatedRequest(Request):
        """DRF request after Weblate's authentication middleware."""

        user: User
        _request: AuthenticatedHttpRequest

    class APIViewSetMixin(viewsets.GenericViewSet):
        """Expose GenericViewSet methods to type checking for API mixins."""

else:

    class APIViewSetMixin:
        pass


COMPONENT_LINK_RESPONSE_SERIALIZER = inline_serializer(
    "ComponentLinkResponseSerializer",
    fields={"data": ComponentSerializer()},
)

REPORT_TASK_RESPONSE_SERIALIZER = inline_serializer(
    "ReportTaskResponseSerializer",
    fields={
        "detail": serializers.CharField(),
        "task_url": serializers.URLField(),
    },
)

DELETION_TRACKING_PARAMETER = OpenApiParameter(
    "background",
    OpenApiTypes.BOOL,
    OpenApiParameter.QUERY,
    description=(
        "Deletion always runs as a task. The default (false) returns 204 No Content "
        "even while deletion is pending. Set to true to receive 202 Accepted and "
        "a task_url for queued work. Eager execution returns 204 No Content."
    ),
)

SCHEDULED_OPERATION_SERIALIZER = inline_serializer(
    "ScheduledOperation",
    fields={"detail": serializers.CharField(), "task_url": serializers.URLField()},
)

REMOVAL_RESPONSES = {
    HTTP_202_ACCEPTED: SCHEDULED_OPERATION_SERIALIZER,
    HTTP_204_NO_CONTENT: None,
}

REPORT_LIST_FILTER_PARAMETERS = [
    OpenApiParameter(
        "kind",
        OpenApiTypes.STR,
        OpenApiParameter.QUERY,
        enum=Report.Kind.values,
        description="Limit results to one report kind.",
    ),
    OpenApiParameter(
        "workspace",
        OpenApiTypes.UUID,
        OpenApiParameter.QUERY,
        description="Limit results to a workspace ID.",
    ),
    OpenApiParameter(
        "project",
        OpenApiTypes.STR,
        OpenApiParameter.QUERY,
        description="Limit results to a project slug.",
    ),
    OpenApiParameter(
        "category",
        OpenApiTypes.INT,
        OpenApiParameter.QUERY,
        description="Limit results to a category ID.",
    ),
    OpenApiParameter(
        "component",
        OpenApiTypes.STR,
        OpenApiParameter.QUERY,
        description="Limit results to a project/component path.",
    ),
]

REPORT_JSON_RESPONSE = OpenApiResponse(
    response={
        "oneOf": [
            {"type": "object", "additionalProperties": True},
            {"type": "array", "items": {}},
        ]
    },
    description="Stored report data without report metadata.",
)
REPORT_HTML_RESPONSE = OpenApiResponse(
    response=OpenApiTypes.STR,
    description="Rendered HTML report.",
)
REPORT_RST_RESPONSE = OpenApiResponse(
    response=OpenApiTypes.STR,
    description="Rendered reStructuredText report.",
)

PROJECT_METRIC_DEFINITIONS = (
    ("translated", "translated", "Number of translated strings.", "integer"),
    ("translated_words", "translated_words", "Number of translated words.", "integer"),
    (
        "translated_chars",
        "translated_chars",
        "Number of translated characters.",
        "integer",
    ),
    ("total", "all", "Total number of strings.", "integer"),
    ("total_words", "all_words", "Total number of words.", "integer"),
    ("total_chars", "all_chars", "Total number of characters.", "integer"),
    ("fuzzy", "fuzzy", "Number of fuzzy strings.", "integer"),
    ("fuzzy_words", "fuzzy_words", "Number of fuzzy words.", "integer"),
    ("fuzzy_chars", "fuzzy_chars", "Number of fuzzy characters.", "integer"),
    (
        "failing",
        "allchecks",
        "Number of strings with failing checks.",
        "integer",
    ),
    (
        "failing_words",
        "allchecks_words",
        "Number of words with failing checks.",
        "integer",
    ),
    (
        "failing_chars",
        "allchecks_chars",
        "Number of characters with failing checks.",
        "integer",
    ),
    ("approved", "approved", "Number of approved strings.", "integer"),
    ("approved_words", "approved_words", "Number of approved words.", "integer"),
    ("approved_chars", "approved_chars", "Number of approved characters.", "integer"),
    (
        "suggestions",
        "suggestions",
        "Number of strings with suggestions.",
        "integer",
    ),
    (
        "comments",
        "comments",
        "Number of strings with unresolved comments.",
        "integer",
    ),
    (
        "translated_percent",
        "translated_percent",
        "Percentage of translated strings.",
        "number",
    ),
    (
        "translated_words_percent",
        "translated_words_percent",
        "Percentage of translated words.",
        "number",
    ),
    (
        "translated_chars_percent",
        "translated_chars_percent",
        "Percentage of translated characters.",
        "number",
    ),
    (
        "approved_percent",
        "approved_percent",
        "Percentage of approved strings.",
        "number",
    ),
    (
        "approved_words_percent",
        "approved_words_percent",
        "Percentage of approved words.",
        "number",
    ),
    (
        "approved_chars_percent",
        "approved_chars_percent",
        "Percentage of approved characters.",
        "number",
    ),
)

PROJECT_OPENMETRICS_NAMES = {
    "suggestions": "strings_with_suggestions",
}

PROJECT_METRIC_VALUE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        **{
            name: {"type": value_type}
            for name, _source, _help_text, value_type in PROJECT_METRIC_DEFINITIONS
        },
    },
    "required": [
        "name",
        *(name for name, _source, _help_text, _type in PROJECT_METRIC_DEFINITIONS),
    ],
}

PROJECT_METRICS_RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": {
        "type": "object",
        "additionalProperties": PROJECT_METRIC_VALUE_SCHEMA,
    },
}

USER_GROUP_REQUEST_SERIALIZER = inline_serializer(
    "UserGroupRequest",
    fields={
        "group_id": serializers.IntegerField(),
        "limit_language_codes": serializers.ListField(
            child=serializers.CharField(), required=False
        ),
    },
)

USER_UPDATE_DESCRIPTION = (
    "Update your account or, with user.edit permission, another account. "
    "Bot accounts cannot edit themselves. "
    "The username, email, and is_bot fields of generated API token accounts "
    "cannot be changed."
)


def parse_limit_language_codes(data: Mapping[str, object]) -> list[Language] | None:
    language_field_name = "limit_language_codes"
    getlist = getattr(data, "getlist", None)
    if language_field_name not in data:
        return None

    language_codes = (
        getlist(language_field_name) if callable(getlist) else data[language_field_name]
    )
    if not isinstance(language_codes, list):
        raise ValidationError(
            {language_field_name: "Expected a list of language codes."}
        )

    for language_code in language_codes:
        if not isinstance(language_code, str) or not language_code:
            raise ValidationError({language_field_name: "Invalid language code."})
        try:
            validate_language_code(language_code)
        except DjangoValidationError as error:
            raise ValidationError(
                {language_field_name: "Invalid language code."}
            ) from error

    unique_language_codes = list(dict.fromkeys(language_codes))
    languages_by_code = Language.objects.in_bulk(
        unique_language_codes, field_name="code"
    )
    missing_language_codes = [
        code for code in unique_language_codes if code not in languages_by_code
    ]
    if missing_language_codes:
        raise ValidationError(
            {
                language_field_name: "Language not found. Missing codes: "
                f"{', '.join(missing_language_codes)}."
            }
        )
    return [languages_by_code[code] for code in unique_language_codes]


def validate_api_team_assignable_user(
    user: User, field_name: str, *, allow_bot: bool = False
) -> None:
    try:
        validate_team_assignable_user(user, allow_bot=allow_bot)
    except DjangoValidationError as error:
        raise ValidationError({field_name: error.messages}) from error


COMPONENT_TRANSLATION_RESPONSE_SERIALIZER = inline_serializer(
    "ComponentTranslationResponseSerializer",
    fields={"data": ComponentTranslationSerializer()},
)


class WeblatePolymorphicProxySerializerExtension(PolymorphicProxySerializerExtension):
    """
    Use anyOf for variants that can match more than one serializer.

    FullUser also matches BasicUser, and BilingualSourceUnit can match
    BilingualUnit. The oneOf emitted without a discriminator would reject
    values that match both schemas.
    """

    priority = 0

    def map_serializer(self, auto_schema, direction):
        schema = super().map_serializer(auto_schema, direction)
        if self.target.component_name in {"NewUnitRequest", "UserResponse"}:
            schema["anyOf"] = schema.pop("oneOf")
        return schema


NEW_UNIT_REQUEST_SERIALIZER = PolymorphicProxySerializer(
    component_name="NewUnitRequest",
    serializers=[
        MonolingualUnitSerializer,
        BilingualUnitSerializer,
        BilingualSourceUnitSerializer,
    ],
    resource_type_field_name=None,
)
USER_RESPONSE_SERIALIZER = PolymorphicProxySerializer(
    component_name="UserResponse",
    serializers=[BasicUserSerializer, FullUserSerializer],
    resource_type_field_name=None,
)

REPO_OPERATIONS: dict[str, tuple[str, str, tuple, dict, bool]] = {
    "push": ("vcs.push", "do_push", (), {}, True),
    "pull": ("vcs.update", "do_update", (), {}, True),
    "pull-rebase": ("vcs.update", "do_update", (), {"method": "rebase"}, True),
    "pull-merge": ("vcs.update", "do_update", (), {"method": "merge"}, True),
    "pull-merge-noff": ("vcs.update", "do_update", (), {"method": "merge_noff"}, True),
    "reset": ("vcs.reset", "do_reset", (), {}, True),
    "reset-keep": ("vcs.reset", "do_reset", (), {"keep_changes": True}, True),
    "cleanup": ("vcs.reset", "do_cleanup", (), {}, True),
    "commit": ("vcs.commit", "commit_pending", ("api",), {}, False),
    "file-sync": ("vcs.reset", "do_file_sync", (), {}, True),
    "file-scan": ("vcs.reset", "do_file_scan", (), {}, True),
}

REPOSITORY_OPERATION_RESPONSES = {
    HTTP_200_OK: RepositoryOperationSerializer,
    HTTP_202_ACCEPTED: RepositoryOperationSerializer,
    HTTP_423_LOCKED: PolymorphicProxySerializer(
        component_name="RepositoryOperationConflict",
        serializers=[RepositoryOperationSerializer, ErrorResponse423Serializer],
        resource_type_field_name=None,
    ),
}

DOC_TEXT = """
<p>See <a href="{0}">the Weblate's Web API documentation</a> for detailed
description of the API.</p>
"""
DELETE_UNIT_LOCKED_DETAIL = gettext_lazy(
    "Could not remove the string because another background operation is in progress. Please try again later."
)


class LockedError(APIException):
    status_code = HTTP_423_LOCKED
    default_detail = gettext_lazy("Could not obtain the lock to perform the operation.")
    default_code = "unknown-locked"


class NotSourceUnit(APIException):
    status_code = HTTP_400_BAD_REQUEST
    default_detail = gettext_lazy("Specified unit id is not a translation source unit.")
    default_code = "not-a-source-unit"


class WeblateExceptionHandler(ExceptionHandler):
    def convert_known_exceptions(self, exc: Exception) -> Exception:
        if isinstance(exc, SearchBudgetExceededError):
            return ValidationError({"q": exc.get_message()})
        if isinstance(exc, RepositoryTemplateError):
            return ValidationError(str(exc))
        if isinstance(exc, RepositoryStorageMoveError):
            return ValidationError(exc.messages)
        if isinstance(exc, WeblateLockTimeoutError):
            if exc.lock.scope == "repository":
                return LockedError(
                    code="repository-locked",
                    detail=gettext(
                        "Could not obtain the repository lock for %s to perform the operation."
                    )
                    % exc.lock.origin,
                )
            if exc.lock.scope == "component:update":
                return LockedError(
                    code="component-locked",
                    detail=gettext(
                        "Could not obtain the update lock for component %s to perform the operation."
                    )
                    % exc.lock.origin,
                )
            if exc.lock.origin:
                return LockedError(
                    detail=gettext(
                        "Could not obtain the %(scope)s lock for %(origin)s to perform the operation."
                    )
                    % {"scope": exc.lock.scope, "origin": exc.lock.origin},
                )
            return LockedError()
        return super().convert_known_exceptions(exc)


def invalid_integer_error(field: str) -> ValidationError:
    return ValidationError({field: "A valid integer is required."})


def not_found_validation_error(field: str, object_name: str) -> ValidationError:
    return ValidationError({field: f"{object_name} not found."})


def not_found_http404(object_name: str) -> Http404:
    return Http404(f"{object_name} not found.")


def get_view_description(view, html=False):
    """
    Given a view class, return a textual description to represent the view.

    This description is used in OPTIONS responses. This function is
    the default for the `VIEW_DESCRIPTION_FUNCTION` setting.
    """
    description = view.__doc__ or ""
    description = formatting.dedent(description)

    if hasattr(getattr(view, "serializer_class", "None"), "Meta"):
        model_name = view.serializer_class.Meta.model.__name__.lower()
        plural_overrides = {
            "category": "categories",
        }
        doc_name = plural_overrides.get(model_name, f"{model_name}s")
        doc_url = get_doc_url("api", doc_name, user=view.request.user)
    else:
        doc_url = get_doc_url("api", user=view.request.user)

    if html:
        return formatting.markup_description(description) + format_html(
            DOC_TEXT, doc_url
        )
    return description


def binary_download_response_schema(description: str):
    return {
        (
            HTTP_200_OK,
            "application/octet-stream",
        ): OpenApiResponse(response=OpenApiTypes.BINARY, description=description)
    }


def association_request(name: str, field_name: str):
    """Document an action that takes a single numeric resource ID."""
    return inline_serializer(name, {field_name: serializers.IntegerField()})


UNIT_SEARCH_PARAMETER = OpenApiParameter(
    "q",
    str,
    OpenApiParameter.QUERY,
    description="Weblate search query to filter the returned translation units.",
)


def get_request_user(request: Request) -> User:
    """Return the Weblate user installed by authentication middleware."""
    user = request.user
    if not isinstance(user, User):
        raise PermissionDenied
    return user


class DownloadViewSet(viewsets.ReadOnlyModelViewSet):
    request: AuthenticatedRequest  # type: ignore[assignment]
    raw_urls: tuple[str, ...] = ()
    raw_formats: tuple[str, ...] = tuple(EXPORTERS)

    def perform_content_negotiation(self, request: Request, force=False):
        """Perform custom content negotiation."""
        if (
            request.resolver_match is not None
            and request.resolver_match.url_name in self.raw_urls
        ):
            fmt = self.format_kwarg
            if fmt is None or fmt in self.raw_formats:
                renderers = self.get_renderers()
                return (renderers[0], renderers[0].media_type)
            msg = (
                f"Format '{fmt}' is not supported. "
                f"Supported formats are: {', '.join(self.raw_formats)}"
            )
            raise Http404(msg)
        return super().perform_content_negotiation(request, force)

    def download_file(
        self, filename: str, content_type: str, component: Component | None = None
    ) -> HttpResponseBase:
        """Download file; component callers must hold the repository lock."""
        repository = (
            component.effective_repo_component.repository if component else None
        )
        if os.path.isdir(filename):
            return zip_download(
                filename,
                [filename],
                name=component.slug if component else "weblate",
            )
        if not os.path.exists(filename) or os.path.islink(filename):
            msg = "File not found"
            raise Http404(msg)
        if repository is not None:
            return snapshot_file_response(filename, content_type, as_attachment=True)
        return IncrementalFileResponse(
            open(filename, "rb"),
            content_type=content_type,
            as_attachment=True,
            filename=os.path.basename(filename),
        )


class WeblateViewSet(DownloadViewSet):
    """Allow to skip content negotiation for certain requests."""

    @staticmethod
    def get_repository_scope_data(
        user,
        selection: ProjectRepositorySelection,
    ) -> dict[str, list[str]]:
        return {
            "included_components": [
                component.full_slug
                for component in filter_accessible_repository_components(
                    user, selection.included_components
                )
            ],
            "skipped_components": [
                component.full_slug
                for component in filter_accessible_repository_components(
                    user, selection.skipped_components
                )
            ],
            "permission_blockers": [
                component.full_slug
                for component in filter_accessible_repository_components(
                    user, selection.permission_blockers
                )
            ],
        }

    def repository_operation(self, request: Request, obj, operation: str):
        permission, method, args, kwargs, takes_request = REPO_OPERATIONS[operation]
        user = get_request_user(request)

        if not user.has_perm(permission, obj):
            raise PermissionDenied

        selection = None
        repository_components = None
        if isinstance(obj, Project):
            selection = get_project_repository_selection(user, obj, (permission,))
            if not selection.repositories:
                raise PermissionDenied
            repository_components = selection.repositories
            kwargs = {**kwargs, "repo_components": repository_components}

        repositories, _display_components = get_repository_components(
            obj, repository_components
        )

        # Reset and reapply may rebuild a missing checkout in its own durable
        # transaction, which cannot be nested. Run it outside this transaction,
        # like the queued task does. Without a commit to hook the reservation
        # release to, hold back follow-up tasks until it is released.
        in_transaction = operation != "reset-keep"
        deferred_tasks: list[Callable[[], None]] = []
        transaction_context = transaction.atomic() if in_transaction else nullcontext()
        deferral_context = (
            nullcontext(deferred_tasks)
            if in_transaction
            else defer_repository_background_tasks()
        )
        with (
            reserve_repository_operation(
                [component.pk for component in repositories],
                cast("RepositoryOperation", operation),
            ) as release_reservation,
            transaction_context as _transaction,
            deferral_context as deferred_tasks,
        ):
            if in_transaction:
                # Register this before repository operations add their
                # follow-ups. Django runs on-commit callbacks in registration
                # order, so the reservation covers the commit but not the
                # follow-up tasks.
                transaction.on_commit(release_reservation)
            if takes_request:
                result = getattr(obj, method)(*args, request, **kwargs)
            else:
                result = getattr(obj, method)(*args, user, **kwargs)
        for publish in deferred_tasks:
            publish()
        data = {"result": result}
        if selection is not None:
            data.update(self.get_repository_scope_data(user, selection))
        return data

    @staticmethod
    def repository_operation_conflict_response(
        request: Request,
        user: User,
        error: RepositoryOperationConflictError,
        scope_data: dict,
    ) -> Response:
        data = {
            "detail": "Another repository operation is already in progress.",
            **scope_data,
        }
        if error.task_id and can_access_repository_operation_task(user, error.task_id):
            data["task_url"] = reverse(
                "api:task-detail",
                kwargs={"pk": error.task_id},
                request=request,
            )
        return Response(data, status=HTTP_423_LOCKED)

    def queue_repository_operation(
        self,
        request: Request,
        obj: Project | Component | Translation,
        operation: RepositoryOperation,
    ) -> Response:
        permission = REPO_OPERATIONS[operation][0]
        user = get_request_user(request)
        if not user.has_perm(permission, obj):
            raise PermissionDenied
        if (
            operation == "commit"
            and isinstance(obj, Translation)
            and not obj.needs_commit()
        ):
            return Response({"result": False})

        selection = None
        repository_components = None
        if isinstance(obj, Project):
            selection = get_project_repository_selection(user, obj, (permission,))
            if not selection.repositories:
                raise PermissionDenied
            repository_components = selection.repositories

        scope_data = (
            self.get_repository_scope_data(user, selection)
            if selection is not None
            else {}
        )
        try:
            queued = queue_repository_operation(
                obj,
                operation,
                user,
                repository_components=repository_components,
            )
        except RepositoryOperationConflictError as error:
            return self.repository_operation_conflict_response(
                request, user, error, scope_data
            )

        if queued.successful is not None:
            return Response({"result": queued.successful, **scope_data})

        detail = (
            "This repository operation is already queued."
            if queued.reused
            else "Repository operation has been queued."
        )
        return Response(
            {
                "detail": detail,
                "task_url": reverse(
                    "api:task-detail",
                    kwargs={"pk": queued.task_id},
                    request=request,
                ),
                **scope_data,
            },
            status=HTTP_202_ACCEPTED,
        )

    @extend_schema(
        description="Return information about VCS repository status.",
        methods=["get"],
        responses=RepositorySerializer,
    )
    @extend_schema(
        description="Perform given operation on the VCS repository.",
        methods=["post"],
        responses=REPOSITORY_OPERATION_RESPONSES,
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=RepoRequestSerializer
    )
    def repository(self, request: Request, **kwargs):
        obj = self.get_object()

        if request.method == "POST":
            request_serializer = RepoRequestSerializer(data=request.data)
            request_serializer.is_valid(raise_exception=True)
            operation = request_serializer.validated_data["operation"]

            if request_serializer.validated_data["background"]:
                return self.queue_repository_operation(request, obj, operation)

            try:
                data = self.repository_operation(request, obj, operation)
            except RepositoryOperationConflictError as error:
                user = get_request_user(request)
                scope_data = {}
                if isinstance(obj, Project):
                    permission = REPO_OPERATIONS[operation][0]
                    selection = get_project_repository_selection(
                        user, obj, (permission,)
                    )
                    scope_data = self.get_repository_scope_data(user, selection)
                return self.repository_operation_conflict_response(
                    request, user, error, scope_data
                )

            storage = get_messages(request)
            if storage:
                data["detail"] = "\n".join(m.message for m in storage)

            return Response(data)

        if not request.user.has_perm("meta:vcs.status", obj):
            raise PermissionDenied

        component_ids = None
        if isinstance(obj, Project):
            user = get_request_user(request)
            selection = get_project_repository_selection(
                user, obj, REPOSITORY_PERMISSIONS
            )
            repo_components = selection.repositories
            component_ids = {
                component.pk for component in selection.included_components
            }
            pending_units = PendingUnitChange.objects.detailed_count(
                obj, component_ids=component_ids
            )
            data = {
                "needs_commit": bool(pending_units["total"]),
                "needs_merge": obj.repo_needs_merge(repo_components=repo_components),
                "needs_push": obj.repo_needs_push(repo_components=repo_components),
                **self.get_repository_scope_data(user, selection),
            }
        else:
            data = {
                "needs_commit": obj.needs_commit(),
                "needs_merge": obj.repo_needs_merge(),
                "needs_push": obj.repo_needs_push(),
            }
            pending_units = PendingUnitChange.objects.detailed_count(obj)

        if isinstance(obj, Project):
            data["url"] = reverse(
                "api:project-repository", kwargs={"slug": obj.slug}, request=request
            )
        else:
            if isinstance(obj, Translation):
                component = obj.component
                data["url"] = reverse(
                    "api:translation-repository",
                    kwargs=get_reverse_kwargs(
                        obj,
                        (
                            "component__project__slug",
                            "component__slug",
                            "language__code",
                        ),
                    ),
                    request=request,
                )
            else:
                component = obj
                data["url"] = reverse(
                    "api:component-repository",
                    kwargs=get_reverse_kwargs(obj, ("project__slug", "slug")),
                    request=request,
                )

            data["remote_commit"] = component.get_last_remote_commit()
            data["weblate_commit"] = component.get_last_commit()
            data["status"] = component.repository.status()
            changes = component.change_set.filter(
                action__in=Change.ACTIONS_REPOSITORY_STATUS
            ).order_by("-id")

            if changes.exists() and changes[0].is_merge_failure():
                data["merge_failure"] = changes[0].target
            else:
                data["merge_failure"] = None

            data["outgoing_commits"] = component.count_repo_outgoing
            data["missing_commits"] = component.count_repo_missing

        data["pending_units"] = pending_units

        response_serializer = RepositorySerializer(data)
        return Response(response_serializer.data)


class MultipleFieldViewSet(WeblateViewSet):
    """
    Multiple field filtering mixin.

    Apply this mixin to any view or viewset to get multiple field filtering based on a
    `lookup_fields` attribute, instead of the default single field filtering.
    """

    lookup_fields: tuple[str, ...]

    def get_object(self):
        # Get the base queryset
        queryset = self.get_queryset()
        # Apply any filter backends
        queryset = self.filter_queryset(queryset)
        # Generate lookup
        lookup = {}
        slug = None
        for field in reversed(self.lookup_fields):
            if field not in {"component__slug", "slug"}:
                lookup[field] = self.kwargs[field]
                continue

            *categories, slug = unquote(self.kwargs[field]).split("/")
            if len(categories) > CATEGORY_DEPTH:
                raise Http404
            lookup[f"{field}__iexact"] = slug
            prefix = field.removesuffix("slug")
            for category in reversed(categories):
                lookup[f"{prefix}category__slug"] = category
                prefix += "category__"
            lookup[f"{prefix}category"] = None

        try:
            obj = get_object_or_404(queryset, **lookup)
        except (
            Component.MultipleObjectsReturned,
            Translation.MultipleObjectsReturned,
        ) as error:
            raise Http404 from error
        component = obj.component if isinstance(obj, Translation) else obj
        if slug is not None and component.slug != slug:
            raise Http404
        return obj


class UserFilter(filters.FilterSet):
    username = filters.CharFilter(field_name="username", lookup_expr="startswith")
    email = filters.CharFilter(field_name="email", lookup_expr="iexact")

    class Meta:
        model = User
        fields = ("username", "id", "is_active", "email")


class UserFilterRestricted(filters.FilterSet):
    """FilterSet for non-admin users, without email to prevent enumeration."""

    username = filters.CharFilter(field_name="username", lookup_expr="startswith")

    class Meta:
        model = User
        fields = ("username", "id", "is_active")


class UserFilterBackend(filters.DjangoFilterBackend):
    """Custom filter backend that selects UserFilter vs UserFilterRestricted."""

    def get_filterset_class(self, view, queryset=None):
        request = getattr(view, "request", None)
        if request is None or getattr(view, "swagger_fake_view", False):
            return UserFilterRestricted
        user = request.user
        if user.is_authenticated and (
            user.has_perm("user.view") or user.has_perm("user.edit")
        ):
            return UserFilter
        return UserFilterRestricted


class ComponentSlugFilter(filters.FilterSet):
    filter = filters.CharFilter(field_name="slug", lookup_expr="icontains")

    class Meta:
        model = Component
        fields = ("filter",)


class MemoryFilter(filters.FilterSet):
    source = filters.CharFilter(field_name="source", lookup_expr="substring")
    source_language = filters.CharFilter(field_name="source_language__code")
    target_language = filters.CharFilter(field_name="target_language__code")
    project = filters.CharFilter(method="filter_project")

    def filter_project(self, queryset, _name, value):
        user = self.request.user
        project_scope = MemoryScope.objects.using(queryset.db).filter(
            memory_id=OuterRef("pk"),
            project__slug=value,
            scope__in=(MemoryScope.SCOPE_PROJECT, MemoryScope.SCOPE_PROJECT_FILE),
        )
        if not (user.is_superuser or user.has_perm("memory.manage")):
            project_scope = project_scope.filter(
                project__in=user.allowed_projects.using(queryset.db)
            )
        return queryset.alias(has_project_scope=Exists(project_scope)).filter(
            has_project_scope=True
        )

    class Meta:
        model = Memory
        fields = (
            "source",
            "source_language",
            "target_language",
            "project",
        )


class MemoryLookupMatchData(TypedDict):
    id: int
    source: str
    target: str
    origin: str
    exact: bool
    quality: int


class MemoryLookupResultData(TypedDict):
    query: str
    match: MemoryLookupMatchData | None


def background_requested(request: Request) -> bool:
    serializer = BackgroundRequestSerializer(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data["background"]


def scheduled_operation_response(
    request: Request, task: AsyncResult, detail: str
) -> Response:
    store_task_metadata(
        task.id,
        user_id=request.user.pk,
        task_kind="resource-operation",
        cancellable=False,
    )
    return Response(
        {
            "detail": detail,
            "task_url": reverse(
                "api:task-detail", kwargs={"pk": task.id}, request=request
            ),
        },
        status=HTTP_202_ACCEPTED,
    )


@contextmanager
def locked_for_storage_move(
    serializer: serializers.BaseSerializer, fields: tuple[str, ...]
) -> Generator[None]:
    """Keep repository paths stable while moving project or category storage."""
    instance = cast("Project | Category", serializer.instance)
    if not any(field in serializer.validated_data for field in fields):
        if isinstance(instance, Category):
            with locked_category_settings(instance) as locked_instance:
                serializer.instance = locked_instance
                yield
            return
        yield
        return
    target_project = serializer.validated_data.get("project")
    target_project_id = (
        target_project.pk
        if isinstance(instance, Category) and target_project is not None
        else None
    )
    with locked_for_rename(
        instance, target_project_id=target_project_id
    ) as locked_instance:
        # The serializer instance was loaded before waiting for repository locks.
        # Save against the locked instance, which also carries lock handover state.
        instance = cast("Project | Category", locked_instance)
        serializer.instance = instance
        instance.invalidate_path_cache()
        if isinstance(instance, Project):
            instance.__dict__.pop("all_repo_components", None)
        elif "project" in serializer.validated_data:
            # The target project can also have been renamed while we waited.
            target = serializer.validated_data["project"]
            serializer.validated_data["project"] = Project.objects.select_for_update(
                no_key=True
            ).get(pk=target.pk)
        if isinstance(instance, Category):
            parent = serializer.validated_data.get("category")
            if parent is not None:
                serializer.validated_data["category"] = (
                    Category.objects.select_for_update().get(pk=parent.pk)
                )
            # The pre-lock validation may no longer match the current project.
            try:
                category_serializer = cast(
                    "serializers.ModelSerializer[Category]", serializer
                )
                category_serializer.validate(category_serializer.validated_data)
            except DjangoValidationError as error:
                detail = (
                    error.message_dict
                    if hasattr(error, "error_dict")
                    else error.messages
                )
                raise ValidationError(detail) from error
        yield


def get_delete_memory_option(request: Request) -> bool:
    """Parse the optional translation-memory cleanup flag for delete requests."""
    boolean_field = serializers.BooleanField()
    body_value = query_value = None
    request_data = request.data
    if not isinstance(request_data, Mapping):
        raise ValidationError({"delete_memory": "Expected an object."})
    if "delete_memory" in request_data:
        body_value = boolean_field.run_validation(request_data["delete_memory"])
    if "delete_memory" in request.query_params:
        query_value = boolean_field.run_validation(
            request.query_params["delete_memory"]
        )
    if body_value is not None and query_value is not None and body_value != query_value:
        raise ValidationError(
            {
                "delete_memory": (
                    "Conflicting values were supplied in the request body and query."
                )
            }
        )
    return body_value if body_value is not None else query_value or False


@extend_schema_view(
    list=extend_schema(
        description=(
            "List users. Unauthenticated users receive no results. Authenticated "
            "users without user.view or user.edit permission see only themselves "
            "unless they search by a username prefix of at least two characters "
            "after trimming surrounding whitespace; "
            "such searches return basic information about matching non-bot users. "
            "Users with either permission can list all users and receive detailed "
            "information. Without user.browse, searches require resource-scoped "
            "discovery; a positive contributes scope or accessible unit context is "
            "then required to discover other users. Unit contexts always require "
            "contributor identity access, independently of directory privileges."
        ),
        parameters=[
            OpenApiParameter(
                "q",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "User search query. Restricted directory modes require a positive "
                    "contributes:project or contributes:project/component scope in every "
                    "matching branch, or an accessible unit context."
                ),
            ),
            OpenApiParameter(
                "username",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Filter by username prefix. Authenticated users without "
                    "user.view or user.edit permission must supply at least two "
                    "characters after trimming surrounding whitespace; their "
                    "searches exclude bot accounts other than "
                    "their own account."
                ),
            ),
            OpenApiParameter(
                "email",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Filter by exact email address, ignoring case. Requires "
                    "user.view or user.edit permission; ignored otherwise."
                ),
            ),
            OpenApiParameter(
                "unit",
                int,
                OpenApiParameter.QUERY,
                description=(
                    "Rank contributors to the given unit first. Requires contributor "
                    "identity access to the unit, independently of directory privileges. "
                    "In restricted directory "
                    "modes, limit results to contributors to its translation."
                ),
            ),
        ],
        responses=USER_RESPONSE_SERIALIZER,
    ),
    retrieve=extend_schema(
        description=(
            "Return information about users, subject to user.profile permission. "
            "Restricted profiles return HTTP 404; self and administrative access "
            "are retained."
        ),
        responses=USER_RESPONSE_SERIALIZER,
    ),
    update=extend_schema(
        summary="Change the user parameters.",
        request=UserUpdateRequestSerializer,
        responses=FullUserSerializer,
        description=USER_UPDATE_DESCRIPTION,
    ),
    partial_update=extend_schema(
        summary="Change the user parameters.",
        request=UserUpdateRequestSerializer,
        responses=FullUserSerializer,
        description=USER_UPDATE_DESCRIPTION,
    ),
    destroy=extend_schema(
        description="Delete user information and mark the user inactive. "
        "Bot accounts cannot delete themselves.",
    ),
)
class UserViewSet(SensitiveSessionVerificationMixin, viewsets.ModelViewSet):
    """Users API."""

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = User.objects.none()
    lookup_field = "username"
    filterset_class = UserFilter
    filter_backends = (UserFilterBackend,)
    sensitive_actions = frozenset(
        {"create", "update", "partial_update", "destroy", "groups"}
    )

    def requires_sensitive_verification(self, request: Request) -> bool:
        if self.action in {"update", "partial_update"}:
            return bool(
                request.user.has_perm("user.edit")
                or (
                    isinstance(request.data, Mapping)
                    and {
                        "email",
                        "username",
                        "is_superuser",
                        "is_active",
                        "date_expires",
                    }
                    & request.data.keys()
                )
            )
        return super().requires_sensitive_verification(request)

    def get_serializer_class(self):
        if getattr(self, "swagger_fake_view", False):
            return FullUserSerializer
        if self.action in {"update", "partial_update"} or (
            self.action == "metadata" and self.request.method == "PUT"
        ):
            if self.request.user.has_perm("user.edit"):
                return FullUserSerializer
            return SelfUserSerializer
        if self.request.user.has_perm("user.view") or self.request.user.has_perm(
            "user.edit"
        ):
            return FullUserSerializer
        return BasicUserSerializer

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return User.objects.none()
        queryset = User.objects.order_by("id")
        if self.action in {"update", "partial_update"} and account_expiry_days():
            # Match the username against the same row the update will save.
            queryset = queryset.select_for_update(of=("self",), no_key=True)
        if not user.has_perm("user.edit") and not user.has_perm("user.view"):
            return queryset
        return queryset.prefetch_related(
            "groups",
            "profile",
            "profile__languages",
            "profile__secondary_languages",
            "profile__watched",
        ).select_related("profile__dashboard_component_list")

    def check_object_permissions(self, request: Request, obj: User) -> None:
        check_profile_access(request.user, obj)
        super().check_object_permissions(request, obj)
        # Metadata temporarily changes the method while leaving the action alone.
        if self.action in {"update", "partial_update", "destroy", "metadata"}:
            if request.method in {"PUT", "PATCH"}:
                self.perm_check(request, obj, allow_self=True, write=True)
            elif request.method == "DELETE":
                self.perm_check(request, obj, write=True)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        add_never_cache_headers(response)
        return response

    @cached_property
    def discovery_unit(self):
        if "unit" not in self.request.GET or not self.request.user.is_authenticated:
            return None
        try:
            return Unit.objects.filter_access(self.request.user).get(
                pk=self.request.GET["unit"]
            )
        except (Unit.DoesNotExist, ValueError, OverflowError):
            return None

    def get_discovery_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return User.objects.none()
        unit = None
        if "unit" in self.request.GET:
            unit = self.discovery_unit
            if unit is None or not can_view_contributor(user, unit):
                return User.objects.none()
        privileged = can_manage_users(user)
        query = self.request.GET.get("q", "")
        scoped = "q" in self.request.GET or "unit" in self.request.GET
        if (
            not privileged
            and "username" not in self.request.GET
            and (not scoped or (can_browse_users(user) and not query))
        ):
            return User.objects.filter(pk=user.pk).order_by("id")
        if (
            not privileged
            and "username" in self.request.GET
            and len(self.request.GET["username"].strip()) < 2
        ):
            return User.objects.none()

        queryset = self.get_queryset()
        bounded = False
        if query:
            try:
                search_filters, annotations = parse_query(
                    query, parser="user", user=user
                )
            except SearchQueryError:
                return User.objects.none()
            bounded = is_resource_bounded(search_filters)
            queryset = (
                queryset.annotate(**annotations).filter(search_filters).distinct()
            )
        if not can_browse_users(user):
            if unit is not None:
                queryset = queryset.filter(
                    change__translation_id=unit.translation_id
                ).distinct()
                bounded = True
            if not bounded:
                # Directory restrictions never hide the caller's own account.
                if "username" in self.request.GET and not scoped:
                    return queryset.filter(pk=user.pk)
                return User.objects.none()
        if (
            not privileged
            and "username" not in self.request.GET
            and query
            and not bounded
        ):
            return User.objects.none()
        return queryset

    def list(self, request, *args, **kwargs):
        """Discover users within the installation's directory policy."""
        queryset = self.get_discovery_queryset().filter_search_access(request.user)
        queryset = self.filter_queryset(queryset)
        queryset = self.order_by_contributions(queryset)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def get_ordering(self) -> str | None:
        if self.action == "list" and self.discovery_unit is not None:
            return "contributor_order"
        return None

    def order_by_contributions(self, queryset):
        """Rank contributors to the given unit first in user listings."""
        unit = self.discovery_unit
        if unit is None:
            return queryset
        # Cursor pagination stores only the first ordering field, so pack the
        # contributor rank and user id into one unique integer. Rank 0 is a
        # unit contributor, 1 a translation contributor, and 2 everyone else.
        # The stride is larger than AutoField ids, so rank groups never overlap.
        contributor_rank = Case(
            When(contributed_unit=True, then=Value(0)),
            When(contributed_translation=True, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
        return queryset.annotate(
            contributed_unit=Exists(
                Change.objects.filter(user=OuterRef("pk"), unit=unit)
            ),
            contributed_translation=Exists(
                Change.objects.filter(user=OuterRef("pk"), translation=unit.translation)
            ),
            contributor_order=ExpressionWrapper(
                contributor_rank * 10_000_000_000 + F("id"),
                output_field=BigIntegerField(),
            ),
        ).order_by("contributor_order")

    def perm_check(
        self,
        request: Request,
        obj: User | None = None,
        *,
        allow_self: bool = False,
        write: bool = False,
    ) -> None:
        if write and obj is not None and obj.account_edit_blocked(request.user):
            self.permission_denied(request, gettext("This user can not be edited."))
        if allow_self and obj is not None and obj == request.user:
            return
        if not request.user.has_perm("user.edit"):
            self.permission_denied(request, "Can not manage Users")

    def create(self, request: Request, *args, **kwargs):
        """Create a new user."""
        self.perm_check(request)
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer) -> None:
        super().perform_create(serializer)
        serializer.instance.audit_superuser_change(
            cast("AuthenticatedHttpRequest", self.request),
            previous_is_superuser=False,
        )

    def destroy(self, request: Request, *args, **kwargs):
        """Delete all user information and mark the user inactive."""
        instance = self.get_object()
        remove_user(instance, cast("AuthenticatedHttpRequest", request))
        return Response(status=HTTP_204_NO_CONTENT)

    def update(self, request: Request, *args, **kwargs):
        with transaction.atomic() if account_expiry_days() else nullcontext():
            return super().update(request, *args, **kwargs)

    def perform_update(self, serializer) -> None:
        # Determine the request's changes against the instance used for validation.
        # An unchanged submitted field must not restore a concurrent account edit.
        for name, value in tuple(serializer.validated_data.items()):
            if getattr(serializer.instance, name) == value:
                del serializer.validated_data[name]
        with transaction.atomic():
            serializer.instance = User.objects.select_for_update().get(
                pk=serializer.instance.pk
            )
            serializer.instance.store_audit_state()
            super().perform_update(serializer)
            serializer.instance.log_audit_state(
                cast("AuthenticatedHttpRequest", self.request)
            )

    @extend_schema(
        description=(
            "Associate groups with a user. Bot accounts cannot change their own "
            "memberships. Site-wide API tokens are managed only in the management "
            "interface."
        ),
        methods=["post"],
        request=USER_GROUP_REQUEST_SERIALIZER,
    )
    @extend_schema(
        description=(
            "Remove a user from a group and return the updated user. A project "
            "token must remain assigned to at least one team. Bot accounts "
            "cannot change their own memberships. Site-wide API tokens are "
            "managed only in the management interface."
        ),
        methods=["delete"],
        responses={HTTP_200_OK: USER_RESPONSE_SERIALIZER},
    )
    @action(detail=True, methods=["post", "delete"])
    def groups(self, request: Request, **kwargs):
        obj = self.get_object()
        self.perm_check(request, obj, write=True)
        if obj.is_site_api_token_bot:
            self.permission_denied(
                request,
                gettext(
                    "Site-wide API tokens can only be changed from the "
                    "management interface."
                ),
            )

        if not isinstance(request.data, Mapping):
            raise ValidationError(
                {api_settings.NON_FIELD_ERRORS_KEY: gettext_lazy("Expected an object.")}
            )

        field_name = "group_id"
        group_id = request.data.get(field_name)
        if group_id is None:
            msg = "Missing group_id parameter"
            raise ValidationError({"group_id": msg})

        try:
            group = Group.objects.get(pk=int(group_id))
        except (TypeError, ValueError) as error:
            raise invalid_integer_error(field_name) from error
        except Group.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Group") from error

        if request.method == "POST":
            limit_languages = parse_limit_language_codes(request.data)
            validate_api_team_assignable_user(obj, "username", allow_bot=True)
            try:
                validate_admin_team_assignment(
                    obj, group, limit_languages=limit_languages
                )
            except DjangoValidationError as error:
                raise ValidationError({"group_id": error.messages}) from error
            had_membership = obj.team_memberships.filter(group=group).exists()
            obj.add_team(request, group)
            if limit_languages is not None:
                TeamMembership.objects.get(user=obj, group=group).set_limit_languages(
                    limit_languages,
                    request,
                    audit=had_membership,
                )
        if request.method == "DELETE":
            if obj.is_bot and not obj.groups.exclude(pk=group.pk).exists():
                raise ValidationError(
                    gettext_lazy("At least one team is required for a project token.")
                )
            obj.remove_team(request, group)
        serializer = self.get_serializer_class()(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        description="List a user's accessible subscriptions.",
        methods=["get"],
        responses=NotificationSerializer(many=True),
    )
    @extend_schema(
        description="Create a subscription for a user. Bot accounts cannot change their own subscriptions.",
        methods=["post"],
        request=NotificationSerializer,
        responses={HTTP_201_CREATED: NotificationSerializer},
    )
    @action(
        detail=True,
        methods=["get", "post"],
        serializer_class=NotificationSerializer(many=True),
    )
    def notifications(self, request: Request, username: str):
        obj = self.get_object()
        if request.method == "POST":
            self.perm_check(request, obj, allow_self=True, write=True)
            with transaction.atomic():
                serializer = NotificationSerializer(
                    data=request.data, context={"request": request}
                )
                serializer.is_valid(raise_exception=True)
                serializer.save(user=obj)
                return Response(serializer.data, status=HTTP_201_CREATED)
        self.perm_check(request, obj, allow_self=True)
        queryset = obj.subscription_set.filter_access(request.user).order_by("id")
        page = self.paginate_queryset(queryset)
        serializer = NotificationSerializer(
            page, many=True, context={"request": request}
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Get a subscription associated with a user.", methods=["get"]
    )
    @extend_schema(
        description="Edit a subscription associated with a user. Bot accounts cannot change their own subscriptions.",
        methods=["put", "patch"],
    )
    @extend_schema(
        description="Delete a subscription associated with a user. Bot accounts cannot change their own subscriptions.",
        methods=["delete"],
        responses={HTTP_204_NO_CONTENT: None},
    )
    @extend_schema(
        parameters=[
            OpenApiParameter("subscription_id", int, OpenApiParameter.PATH),
        ],
        responses=NotificationSerializer,
        request=NotificationSerializer,
    )
    @action(
        detail=True,
        methods=["get", "put", "patch", "delete"],
        url_path="notifications/(?P<subscription_id>[0-9]+)",
        serializer_class=NotificationSerializer,
    )
    def notifications_details(
        self, request: Request, username: str, subscription_id: int
    ):
        obj = self.get_object()

        self.perm_check(
            request,
            obj,
            allow_self=True,
            write=request.method in {"PUT", "PATCH", "DELETE"},
        )

        queryset = obj.subscription_set
        if request.method != "DELETE":
            queryset = queryset.filter_access(request.user)
        try:
            subscription = queryset.get(id=subscription_id)
        except Subscription.DoesNotExist as error:
            msg = "Subscription"
            raise not_found_http404(msg) from error

        if request.method == "DELETE":
            subscription.delete()
            return Response(status=HTTP_204_NO_CONTENT)

        if request.method in {"PUT", "PATCH"}:
            serializer = NotificationSerializer(
                subscription,
                data=request.data,
                context={"request": request},
                partial=request.method == "PATCH",
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()
        else:
            serializer = NotificationSerializer(
                subscription, context={"request": request}
            )

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        description="List statistics of a user.",
        methods=["get"],
        tags=["users", "statistics"],
        responses=UserStatisticsSerializer,
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
    )
    def statistics(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer = UserStatisticsSerializer(obj, context={"request": request})

        return Response(serializer.data)

    @extend_schema(
        description="List translation contributions of a user.",
        methods=["get"],
        tags=["users", "contributions"],
        responses=TranslationSerializer(many=True),
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
    )
    def contributions(self, request: Request, **kwargs):
        user_translation_ids = (
            Change.objects.content()
            .filter(user=self.get_object())
            .order_by()
            .values("translation")
        )
        user_translations = (
            contributor_translations(get_request_user(request))
            .prefetch()
            .filter(id__in=user_translation_ids)
            .order()
        )

        page = self.paginate_queryset(user_translations)

        serializer = TranslationSerializer(
            page,
            many=True,
            context={"request": request},
        )

        return self.get_paginated_response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        description=(
            "List teams the user can access. Users with group.view or group.edit "
            "permission can see all teams."
        )
    ),
    create=extend_schema(description="Create a new group."),
    retrieve=extend_schema(description="Return information about a group."),
    partial_update=extend_schema(description="Change the group parameters."),
)
class GroupViewSet(SensitiveSessionVerificationMixin, viewsets.ModelViewSet):
    """Groups API."""

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = Group.objects.none()
    serializer_class = GroupSerializer
    lookup_field = "id"

    def requires_sensitive_verification(self, request: Request) -> bool:
        return request.method not in {"GET", "HEAD", "OPTIONS"}

    def get_queryset(self):
        user = self.request.user
        if user.has_perm("group.edit") or user.has_perm("group.view"):
            queryset = Group.objects.all()
        else:
            queryset = Group.objects.filter(
                Q(user=user)
                | Q(admins=user)
                | Q(defining_project__in=user.projects_with_perm("project.permissions"))
                | Q(
                    defining_workspace__in=user.workspaces_with_perm(
                        "workspace.edit_members"
                    )
                )
            ).distinct()
        return (
            queryset.select_related("defining_project", "defining_workspace")
            .prefetch_related(
                "roles",
                "languages",
                "projects",
                "componentlists",
                "components",
                "admins",
            )
            .order_by("id")
        )

    def perm_check(
        self,
        request: Request,
        group: Group | None = None,
        project: Project | None = None,
        workspace: Workspace | None = None,
    ) -> None:
        # if a project is provided and the user has the required permission to edit teams in the project, allow access
        if project is not None and request.user.has_perm("meta:team.edit", project):
            return
        if workspace is not None and request.user.has_perm("meta:team.edit", workspace):
            return

        if (group is None and not self.request.user.has_perm("group.edit")) or (
            group is not None and not request.user.has_perm("meta:team.edit", group)
        ):
            self.permission_denied(request, "Can not manage groups")

    def scoped_assignment_check(
        self, group: Group, field_name: str, message: str
    ) -> None:
        if (
            group.defining_project_id is not None
            or group.defining_workspace_id is not None
        ):
            raise ValidationError({field_name: message})

    def workspace_assignment_check(
        self, group: Group, field_name: str, message: str
    ) -> None:
        if group.defining_workspace_id is not None:
            raise ValidationError({field_name: message})

    def update(self, request: Request, *args, **kwargs):
        """Change the group parameters."""
        self.perm_check(request, self.get_object())
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer) -> None:
        self.perm_check(
            self.request,
            project=serializer.validated_data.get("defining_project"),
            workspace=serializer.validated_data.get("defining_workspace"),
        )
        with transaction.atomic():
            super().perform_create(serializer)
            log_team_changes(serializer.instance, None, self.request.user, self.request)

    def perform_update(self, serializer: GroupSerializer) -> None:
        with audit_team_changes(serializer.instance, self.request.user, self.request):
            super().perform_update(serializer)

    def perform_destroy(self, instance: Group) -> None:
        with audit_team_changes(instance, self.request.user, self.request):
            super().perform_destroy(instance)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete the group."""
        self.perm_check(request, self.get_object())
        return super().destroy(request, *args, **kwargs)

    @extend_schema(
        summary="Assign a role to a team",
        description="The caller must be able to edit the team, and the role must be assignable to that team.",
        request=association_request("TeamRoleAssignment", "role_id"),
    )
    @action(detail=True, methods=["post"])
    def roles(self, request: AuthenticatedRequest, **kwargs) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)

        if "role_id" not in request.data:
            msg = "Missing role_id parameter"
            raise ValidationError({"role_id": msg})

        field_name = "role_id"
        try:
            role = Role.objects.get(pk=int(request.data[field_name]))
        except (TypeError, ValueError) as error:
            raise invalid_integer_error(field_name) from error
        except Role.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Role") from error

        if not Role.objects.assignable_to_team(obj).filter(pk=role.pk).exists():
            raise ValidationError(
                {"role_id": gettext("This role cannot be assigned to this team.")}
            )

        with audit_team_changes(obj, request.user, request):
            obj.roles.add(role)
        serializer = self.serializer_class(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        description="Delete a role from a group.",
        methods=["delete"],
        parameters=[OpenApiParameter("role_id", int, OpenApiParameter.PATH)],
    )
    @action(detail=True, methods=["delete"], url_path="roles/(?P<role_id>[0-9]+)")
    # pylint: disable-next=redefined-builtin
    def delete_roles(self, request: AuthenticatedRequest, id, role_id) -> Response:  # ruff: ignore[builtin-parameter-shadowing]
        obj = self.get_object()
        self.perm_check(request, obj)

        try:
            role = obj.roles.get(pk=role_id)
        except Role.DoesNotExist as error:
            msg = "Role"
            raise not_found_http404(msg) from error

        with audit_team_changes(obj, request.user, request):
            obj.roles.remove(role)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Assign a language to a team",
        description="Requires permission to edit the team. Workspace teams cannot be assigned languages this way.",
        request=inline_serializer(
            "TeamLanguageAssignment", {"language_code": serializers.CharField()}
        ),
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def languages(self, request: AuthenticatedRequest, **kwargs) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.workspace_assignment_check(
            obj,
            "language_code",
            gettext("Cannot change languages on a workspace team."),
        )

        if "language_code" not in request.data:
            msg = "Missing language_code parameter"
            raise ValidationError({"language_code": msg})

        field_name = "language_code"
        language_code = request.data[field_name]
        if not isinstance(language_code, str) or not language_code:
            raise ValidationError({field_name: "Invalid language code."})

        try:
            language = Language.objects.get(code=language_code)
        except Language.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Language") from error

        with audit_team_changes(obj, request.user, request):
            obj.languages.add(language)
        serializer = self.serializer_class(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        description="Delete a language from a group.",
        methods=["delete"],
        parameters=[OpenApiParameter("language_code", str, OpenApiParameter.PATH)],
    )
    @action(
        detail=True, methods=["delete"], url_path="languages/(?P<language_code>[^/.]+)"
    )
    def delete_languages(
        self,
        request: AuthenticatedRequest,
        # pylint: disable-next=redefined-builtin
        id: str,  # ruff: ignore[builtin-parameter-shadowing]
        language_code: str,
    ) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.workspace_assignment_check(
            obj,
            "language_code",
            gettext("Cannot change languages on a workspace team."),
        )

        try:
            language = obj.languages.get(code=language_code)
        except Language.DoesNotExist as error:
            msg = "Language"
            raise not_found_http404(msg) from error
        with audit_team_changes(obj, request.user, request):
            obj.languages.remove(language)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Assign a project to a team",
        description="Requires permission to edit the team. Project and workspace teams cannot be assigned projects this way.",
        request=association_request("TeamProjectAssignment", "project_id"),
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def projects(self, request: AuthenticatedRequest, **kwargs) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.scoped_assignment_check(
            obj, "project_id", gettext("Cannot change projects on a scoped team.")
        )

        if "project_id" not in request.data:
            msg = "Missing project_id parameter"
            raise ValidationError({"project_id": msg})

        field_name = "project_id"
        try:
            project = Project.objects.get(
                pk=int(request.data[field_name]),
            )
        except (TypeError, ValueError) as error:
            raise invalid_integer_error(field_name) from error
        except Project.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Project") from error
        with audit_team_changes(obj, request.user, request):
            obj.projects.add(project)
        serializer = self.serializer_class(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(description="Delete a project from a group.", methods=["delete"])
    @action(detail=True, methods=["delete"], url_path="projects/(?P<project_id>[0-9]+)")
    def delete_projects(
        self,
        request: AuthenticatedRequest,
        # pylint: disable-next=redefined-builtin
        id: str,  # ruff: ignore[builtin-parameter-shadowing]
        project_id: str,
    ) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.scoped_assignment_check(
            obj, "project_id", gettext("Cannot change projects on a scoped team.")
        )

        try:
            project = obj.projects.get(pk=project_id)
        except Project.DoesNotExist as error:
            msg = "Project"
            raise not_found_http404(msg) from error
        with audit_team_changes(obj, request.user, request):
            obj.projects.remove(project)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Assign a component list to a team",
        description="Requires permission to edit the team. Project and workspace teams cannot be assigned component lists this way.",
        request=association_request("TeamComponentListAssignment", "component_list_id"),
    )
    @action(detail=True, methods=["post"])
    def componentlists(self, request: AuthenticatedRequest, **kwargs) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.scoped_assignment_check(
            obj,
            "component_list_id",
            gettext("Cannot change component lists on a scoped team."),
        )

        if "component_list_id" not in request.data:
            msg = "Missing component_list_id parameter"
            raise ValidationError({"component_list_id": msg})

        field_name = "component_list_id"
        try:
            component_list = ComponentList.objects.get(
                pk=int(request.data[field_name]),
            )
        except (TypeError, ValueError) as error:
            raise invalid_integer_error(field_name) from error
        except ComponentList.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Component list") from error
        with audit_team_changes(obj, request.user, request):
            obj.componentlists.add(component_list)
        serializer = self.serializer_class(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        description="Delete a componentlist from a group.", methods=["delete"]
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path="componentlists/(?P<component_list_id>[0-9]+)",
    )
    def delete_componentlists(
        self,
        request: AuthenticatedRequest,
        # pylint: disable-next=redefined-builtin
        id,  # ruff: ignore[builtin-parameter-shadowing]
        component_list_id,
    ):
        obj = self.get_object()
        self.perm_check(request, obj)
        self.scoped_assignment_check(
            obj,
            "component_list_id",
            gettext("Cannot change component lists on a scoped team."),
        )
        try:
            component_list = obj.componentlists.get(pk=component_list_id)
        except ComponentList.DoesNotExist as error:
            msg = "Component list"
            raise not_found_http404(msg) from error
        with audit_team_changes(obj, request.user, request):
            obj.componentlists.remove(component_list)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Assign a component to a team",
        description=(
            "Requires permission to edit the team. Project teams can only be "
            "assigned components in their own project. Workspace teams cannot "
            "be assigned components this way."
        ),
        request=association_request("TeamComponentAssignment", "component_id"),
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def components(self, request: AuthenticatedRequest, **kwargs) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.workspace_assignment_check(
            obj,
            "component_id",
            gettext("Cannot change components on a workspace team."),
        )
        if "component_id" not in request.data:
            msg = "Missing component_id parameter"
            raise ValidationError({"component_id": msg})

        field_name = "component_id"
        if obj.defining_project_id is not None:
            component_queryset = obj.defining_project.component_set
        elif request.user.has_perm("group.edit"):
            component_queryset = Component.objects
        else:
            component_queryset = Component.objects.filter_access(
                get_request_user(request)
            )
        try:
            component = component_queryset.get(pk=int(request.data[field_name]))
        except (TypeError, ValueError) as error:
            raise invalid_integer_error(field_name) from error
        except Component.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Component") from error
        with audit_team_changes(obj, request.user, request):
            obj.components.add(component)
        serializer = self.serializer_class(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(description="Delete a component from a group.", methods=["delete"])
    @action(
        detail=True, methods=["delete"], url_path="components/(?P<component_id>[0-9]+)"
    )
    def delete_components(
        self,
        request: AuthenticatedRequest,
        # pylint: disable-next=redefined-builtin
        id: str,  # ruff: ignore[builtin-parameter-shadowing]
        component_id: str,
    ) -> Response:
        obj = self.get_object()
        self.perm_check(request, obj)
        self.workspace_assignment_check(
            obj,
            "component_id",
            gettext("Cannot change components on a workspace team."),
        )

        try:
            component = obj.components.get(pk=component_id)
        except Component.DoesNotExist as error:
            msg = "Component"
            raise not_found_http404(msg) from error
        with audit_team_changes(obj, request.user, request):
            obj.components.remove(component)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Grant team administrator access",
        description="Requires permission to manage users on the team or to edit the team.",
        request=association_request("TeamAdministratorAssignment", "user_id"),
        responses=inline_serializer(
            "TeamAdministratorGrant", {"detail": serializers.CharField()}
        ),
    )
    @action(detail=True, methods=["post"], url_path="admins")
    # pylint: disable-next=redefined-builtin
    def grant_admin(self, request: AuthenticatedRequest, id) -> Response:  # ruff: ignore[builtin-parameter-shadowing]
        group = self.get_object()
        if not request.user.has_perm("meta:team.users", group):
            self.perm_check(request, group)
        user_id = request.data.get("user_id")
        if not user_id:
            msg = "User ID is required"
            raise ValidationError({"user_id": msg})

        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist as error:
            msg = "User not found"
            raise ValidationError({"user_id": msg}) from error
        validate_api_team_assignable_user(user, "user_id")
        try:
            validate_admin_team_assignment(user, group, team_admin=True)
        except DjangoValidationError as error:
            raise ValidationError({"user_id": error.messages}) from error
        with audit_team_changes(group, request.user, request):
            group.admins.add(user)
        user.add_team(cast("AuthenticatedHttpRequest", request), group)
        return Response(
            {"detail": "Administration rights granted."}, status=HTTP_200_OK
        )

    @extend_schema(
        description="Remove a team administrator and return the updated team.",
        methods=["delete"],
        responses={HTTP_200_OK: GroupSerializer},
    )
    @action(detail=True, methods=["delete"], url_path="admins/(?P<user_pk>[0-9]+)")
    # pylint: disable-next=redefined-builtin
    def revoke_admin(self, request: AuthenticatedRequest, id, user_pk) -> Response:  # ruff: ignore[builtin-parameter-shadowing]
        group = self.get_object()
        if not request.user.has_perm("meta:team.users", group):
            self.perm_check(request, group)
        try:
            user = group.admins.get(pk=user_pk)  # Using user_pk from the URL path
        except User.DoesNotExist as error:
            msg = "User not found"
            raise ValidationError(msg) from error

        with audit_team_changes(group, request.user, request):
            group.admins.remove(user)
        serializer = GroupSerializer(group, context={"request": request})
        return Response(serializer.data, status=HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        description="Return a list of all roles associated with the user."
    ),
    retrieve=extend_schema(description="Return information about a role."),
    partial_update=extend_schema(description="Change the role parameters."),
)
class RoleViewSet(SensitiveSessionVerificationMixin, viewsets.ModelViewSet):
    """Roles API."""

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = Role.objects.none()
    serializer_class = RoleSerializer
    lookup_field = "id"

    def requires_sensitive_verification(self, request: Request) -> bool:
        return request.method not in {"GET", "HEAD", "OPTIONS"}

    def get_queryset(self):
        user = self.request.user
        if user.has_perm("role.edit") or user.has_perm("role.view"):
            return Role.objects.order_by("id").prefetch_related("permissions")
        return (
            Role.objects.filter(group__in=user.groups.all())
            .order_by("id")
            .distinct()
            .prefetch_related("permissions")
        )

    def perm_check(self, request: Request) -> None:
        if not request.user.has_perm("role.edit"):
            self.permission_denied(request, "Can not manage roles")

    def update(self, request: Request, *args, **kwargs):
        """Change the role parameters."""
        self.perm_check(request)
        return super().update(request, *args, **kwargs)

    def create(self, request: Request, *args, **kwargs):
        """Create a new role."""
        self.perm_check(request)
        return super().create(request, *args, **kwargs)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete a role."""
        self.perm_check(request)
        if self.get_object().is_builtin:
            self.permission_denied(request, "Built-in roles cannot be deleted")
        return super().destroy(request, *args, **kwargs)

    @extend_schema(request=None, responses=RoleSerializer)
    @action(detail=True, methods=["post"])
    def reset(self, request: Request, **kwargs):
        """Reset a built-in role to its current default permissions."""
        self.perm_check(request)
        role = self.get_object()
        if not role.is_builtin:
            msg = "Only built-in roles can be reset."
            raise ValidationError(msg)
        role.reset_permissions()
        return Response(self.get_serializer(role).data)


def validate_report_scope_access(user, scope) -> None:
    if scope is None:
        return
    if isinstance(scope, Workspace):
        allowed = scope.can_view(user) or user.has_perm("reports.view", scope)
    elif isinstance(scope, Project):
        allowed = user.allowed_projects.filter(pk=scope.pk).exists()
    elif isinstance(scope, Category):
        allowed = user.allowed_projects.filter(pk=scope.project_id).exists()
    else:
        allowed = user.can_access_component(scope)
    if not allowed:
        raise Http404


def enqueue_report(request: Request, serializer: ReportCreateSerializer) -> Response:
    serializer.is_valid(raise_exception=True)
    scope = serializer.validated_data["scope"]
    validate_report_scope_access(request.user, scope)
    kind = serializer.validated_data["kind"]
    can_view = request.user.has_perm("reports.view", scope)
    if (
        kind in {Report.Kind.COST_ESTIMATE, Report.Kind.TRANSLATOR_WORK}
        and not can_view
    ):
        raise PermissionDenied
    scope_type, scope_id = get_report_scope_values(scope)
    task = generate_report.delay(
        kind=kind,
        parameters=serializer.get_parameters(own_data=not can_view),
        user_id=request.user.pk,
        scope_type=scope_type,
        scope_id=scope_id,
        target="api",
    )
    store_task_metadata(task.id, user_id=request.user.id)
    return Response(
        {
            "detail": gettext("Report generation scheduled."),
            "task_url": reverse("api:task-detail", kwargs={"pk": task.id}),
        },
        status=HTTP_202_ACCEPTED,
    )


class ReportsMixin(APIViewSetMixin):
    @extend_schema(
        methods=["get"],
        description="List accessible reports generated directly for this scope.",
        responses=ReportListSerializer(many=True),
    )
    @extend_schema(
        methods=["post"],
        description=(
            "Schedule report generation using the endpoint object as the complete "
            "report scope."
        ),
        request=ScopedReportCreateSerializer,
        responses={HTTP_202_ACCEPTED: REPORT_TASK_RESPONSE_SERIALIZER},
    )
    @action(
        detail=True,
        methods=["get", "post"],
        permission_classes=(IsAuthenticated,),
    )
    def reports(self, request, **kwargs):
        if request.user.is_anonymous:
            self.permission_denied(request, "Must be authenticated to access reports")
        scope = self.get_object()
        if request.method == "POST":
            create_serializer = ScopedReportCreateSerializer(
                data=request.data,
                context={"request": request, "scope": scope},
            )
            return enqueue_report(request, create_serializer)

        scope_type, _scope_id = get_report_scope_values(scope)
        reports = (
            Report.objects.select_related(
                "creator", "workspace", "project", "category", "component"
            )
            .metadata()
            .filter(**{scope_type: scope})
            .filter_access(request.user)
        )
        page = self.paginate_queryset(reports)
        list_serializer = ReportListSerializer(
            page if page is not None else reports,
            many=True,
            context={"request": request},
        )
        if page is not None:
            return self.get_paginated_response(list_serializer.data)
        return Response(list_serializer.data)


class AnnouncementsMixin(APIViewSetMixin):
    def get_context(self, obj):
        project = None
        category = None
        component = None
        language = None
        if isinstance(obj, Project):
            project = obj
        if isinstance(obj, ProjectLanguage):
            project = obj.project
            language = obj.language
        if isinstance(obj, Category):
            category = obj
        if isinstance(obj, Component):
            project = obj.project
            component = obj
        if isinstance(obj, Translation):
            project = obj.component.project
            component = obj.component
            language = obj.language

        return (project, category, component, language)

    def get_announcements(self, obj):
        project, category, component, language = self.get_context(obj)
        if category is not None:
            return Announcement.objects.filter(
                category=category,
                component=component,
                language=language,
            )

        return Announcement.objects.filter(
            project=project,
            category=category,
            component=component,
            language=language,
        )

    @extend_schema(
        description="Return announcements.",
        methods=["get"],
        responses=AnnouncementSerializer(many=True),
    )
    @extend_schema(
        description="Create an announcement.",
        methods=["post"],
        responses={HTTP_201_CREATED: AnnouncementSerializer},
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=AnnouncementSerializer
    )
    def announcements(self, request: Request, **kwargs):
        obj = self.get_object()
        return self._announcements(obj, request, **kwargs)

    def _announcements(self, obj, request: Request, **kwargs):
        if request.method == "POST":
            project, category, component, language = self.get_context(obj)
            if not request.user.has_perm("announcement.add", obj):
                self.permission_denied(request, "Can not create announcement")
            serializer = AnnouncementSerializer(
                data=request.data,
                context={
                    "request": request,
                    "project": project,
                    "category": category,
                    "component": component,
                    "language": language,
                },
            )
            serializer.is_valid(raise_exception=True)
            serializer.save(
                project=project,
                category=category,
                component=component,
                language=language,
                user=request.user,
            )
            return Response(
                serializer.data,
                status=HTTP_201_CREATED,
            )

        # GET request - return specific announcements
        queryset = self.get_announcements(obj).order_by("id")
        page = self.paginate_queryset(queryset)
        serializer = AnnouncementSerializer(
            page, many=True, context={"request": request}
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Delete an announcement.",
        methods=["delete"],
        parameters=[OpenApiParameter("announcement_id", int, OpenApiParameter.PATH)],
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path="announcements/(?P<announcement_id>[0-9]+)",
    )
    def delete_announcement(self, request: Request, announcement_id, **kwargs):
        obj = self.get_object()
        return self._delete_announcement(obj, request, announcement_id, **kwargs)

    def _delete_announcement(self, obj, request: Request, announcement_id, **kwargs):
        try:
            announcement = self.get_announcements(obj).get(id=announcement_id)
        except Announcement.DoesNotExist as error:
            msg = f"Announcement with ID {announcement_id} was not found"
            raise Http404(msg) from error

        if not request.user.has_perm("announcement.delete", announcement):
            self.permission_denied(request, "Can not delete announcement")

        announcement.delete()

        return Response(status=HTTP_204_NO_CONTENT)


@extend_schema_view(
    list=extend_schema(description="Return a list of all projects."),
    retrieve=extend_schema(description="Return information about a project."),
    partial_update=extend_schema(description="Edit a project by a PATCH request."),
    reports=extend_schema(description="List or create reports scoped to a project."),
    destroy=extend_schema(
        description="Delete a project.",
        responses={
            HTTP_202_ACCEPTED: inline_serializer(
                "ProjectDeleteResponseSerializer",
                fields={
                    "detail": serializers.CharField(),
                    "task_url": serializers.URLField(),
                },
            )
        },
    ),
)
class ProjectViewSet(
    SensitiveSessionVerificationMixin,
    WeblateViewSet,
    UpdateModelMixin,
    CreateModelMixin,
    DestroyModelMixin,
    ReportsMixin,
    AnnouncementsMixin,
):
    """Translation projects API."""

    def get_ordering(self) -> tuple[str, str] | None:
        if self.action == "changes":
            return ("-timestamp", "-id")
        return None

    sensitive_fields = frozenset({"access_control", "public_sharing", "enforced_2fa"})

    def requires_sensitive_verification(self, request: Request) -> bool:
        return (
            self.action in {"update", "partial_update"}
            and isinstance(request.data, Mapping)
            and bool(self.sensitive_fields & request.data.keys())
        )

    raw_urls: tuple[str, ...] = ("project-file", "project-language-file")
    raw_formats = ("zip", *(f"zip:{exporter}" for exporter in EXPORTERS))

    queryset = Project.objects.none()
    serializer_class = ProjectSerializer
    lookup_field = "slug"
    request: AuthenticatedRequest  # type: ignore[assignment]

    @extend_schema(
        parameters=[OpenApiParameter("language", str, OpenApiParameter.PATH)],
        request=WorkflowSettingSerializer,
        responses={
            HTTP_200_OK: WorkflowSettingSerializer,
            HTTP_409_CONFLICT: OpenApiResponse(
                description="Multiple project-language workflow overrides exist."
            ),
        },
        methods=["GET", "PATCH"],
    )
    @extend_schema(
        parameters=[OpenApiParameter("language", str, OpenApiParameter.PATH)],
        responses={
            HTTP_204_NO_CONTENT: None,
            HTTP_409_CONFLICT: OpenApiResponse(
                description="Multiple project-language workflow overrides exist."
            ),
        },
        methods=["DELETE"],
    )
    @action(
        detail=True,
        methods=["get", "patch", "delete"],
        url_path=r"languages/(?P<language>[^/.]+)/workflow",
    )
    def language_workflow(self, request: Request, language: str, **kwargs):
        project = self.get_object()
        language_obj = get_object_or_404(Language, code=language)
        if request.method != "GET" and not request.user.has_perm(
            "project.edit", project
        ):
            self.permission_denied(
                request, "Project management permission is required."
            )
        with (
            source_project_gate([project.pk], exclusive=True)
            if request.method != "GET"
            else nullcontext()
        ):
            instances = list(
                project.workflowsetting_set.filter(language=language_obj)[:2]
            )
            if len(instances) > 1:
                return Response(
                    {
                        "detail": "Multiple workflows exist for this project and language."
                    },
                    status=HTTP_409_CONFLICT,
                )
            instance = instances[0] if instances else None
            if request.method == "DELETE":
                if instance:
                    instance.delete()
                return Response(status=HTTP_204_NO_CONTENT)
            if instance is None:
                inherited = project.project_languages[language_obj].workflow_settings
                defaults = {"translation_review": project.translation_review}
                if inherited is not None:
                    defaults = {
                        field: getattr(inherited, field)
                        for field in WorkflowSettingSerializer.Meta.fields
                        if field not in {"language", "source_language"}
                    }
                    defaults["translation_review"] &= project.enable_review
                instance = WorkflowSetting(
                    project=project,
                    language=language_obj,
                    **defaults,
                )
            if request.method == "PATCH":
                serializer = WorkflowSettingSerializer(
                    instance, data=request.data, partial=True
                )
                serializer.is_valid(raise_exception=True)
                try:
                    serializer.save()
                except DjangoValidationError as error:
                    raise ValidationError(error.message_dict) from error
                return Response(serializer.data)
            return Response(WorkflowSettingSerializer(instance).data)

    def get_create_workspaces(self, request: Request):
        user = get_request_user(request)
        workspaces = user.workspaces_with_perm("workspace.add_project")
        if "weblate.billing" in settings.INSTALLED_APPS:
            # ruff: ignore[import-outside-top-level]
            from weblate.billing.models import Billing

            valid_billing_workspaces = Billing.objects.for_user_within_limits(
                user
            ).values("workspace")
            workspaces = workspaces.filter(
                Q(billing__isnull=True) | Q(pk__in=valid_billing_workspaces)
            )
        return workspaces

    def get_queryset(self):
        return self.request.user.allowed_projects.prefetch_related(
            "addon_set"
        ).order_by("id")

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        if not isinstance(queryset, ProjectQuerySet):
            return page
        if page is None:
            return None
        return prefetch_project_flags(
            cast("list[Project]", page), user=self.request.user
        )

    @extend_schema(
        description=(
            "Return information about VCS repository status. The project response "
            "summarizes all eligible repositories and lists included and skipped "
            "components. A repository is included only when the caller has VCS "
            "permission on its owning component."
        ),
        methods=["get"],
        responses=RepositorySerializer,
    )
    @extend_schema(
        description=(
            "Perform given operation on the VCS repository. Process repositories "
            "whose owning components grant the requested VCS permission and skip "
            "the others. The request is denied when no repository is eligible."
        ),
        methods=["post"],
        responses=REPOSITORY_OPERATION_RESPONSES,
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=RepoRequestSerializer
    )
    def repository(self, request: Request, **kwargs):  # type: ignore[override]
        return super().repository(request, **kwargs)  # type: ignore[arg-type]

    @extend_schema(
        description="Return a list of translation components in the given project.",
        methods=["get"],
        responses=ProjectComponentSerializer(many=True),
    )
    @extend_schema(
        summary="Create a translation component",
        description=(
            "Requires permission to edit the project. The project comes from the URL. "
            "For a component backed by an external repository, supply its repository "
            "and file settings. Weblate automatically shares eligible repositories "
            "within the project unless `disable_autoshare` is set.\n\n"
            "Use multipart data with `zipfile` or `docfile` to initialize a local "
            "repository. When using `from_component`, supply a component ID or "
            "project/component path that you can edit. The new component inherits "
            "its configuration and translations. Repository settings and file "
            "uploads cannot be combined with `from_component`.\n\n"
            "Follow the returned `task_url` if initialization continues in the background."
        ),
        methods=["post"],
        request={
            "application/json": ComponentCreateRequestSerializer,
            "multipart/form-data": ComponentCreateMultipartRequestSerializer,
        },
        responses={HTTP_201_CREATED: ComponentSerializer},
        parameters=[
            OpenApiParameter(
                "Location",
                OpenApiTypes.URI,
                OpenApiParameter.HEADER,
                response=[HTTP_201_CREATED],
                description="URL of the created component.",
            ),
        ],
        examples=[
            OpenApiExample(
                "Create a component from a repository",
                request_only=True,
                value={
                    "name": "Application",
                    "slug": "app",
                    "vcs": "git",
                    "repo": "https://example.com/translations.git",
                    "branch": "main",
                    "filemask": "locale/*.po",
                    "file_format": "po",
                },
            ),
        ],
    )
    @action(
        detail=True,
        methods=["get", "post"],
        parser_classes=(
            parsers.JSONParser,
            parsers.MultiPartParser,
            parsers.FormParser,
            parsers.FileUploadParser,
        ),
        serializer_class=ComponentSerializer,
    )
    def components(self, request: Request, **kwargs):
        obj = self.get_object()
        if request.method == "POST":
            if not request.user.has_perm("project.edit", obj):
                self.permission_denied(request, "Can not create components")
            serializer = ComponentSerializer(
                data=request.data, context={"request": request, "project": obj}
            )
            created = False
            try:
                with transaction.atomic():
                    if (
                        "weblate.billing" in settings.INSTALLED_APPS
                        and obj.workspace_id is not None
                        and not request.user.is_superuser
                    ):
                        from weblate.billing.models import Billing  # ruff: ignore[import-outside-top-level]

                        try:
                            Billing.objects.lock_component_creation(obj.workspace_id)
                        except DjangoValidationError:
                            self.permission_denied(
                                request, "No valid billing found or limit exceeded."
                            )
                    serializer.is_valid(raise_exception=True)
                    serializer.save()
                    component = serializer.instance
                    if component is None:
                        msg = "Component serializer did not produce an instance"
                        raise RuntimeError(msg)
                    component.post_create(self.request.user, origin="api")
                created = True
            finally:
                if created:
                    serializer.preserve_uploaded_repository()
                else:
                    serializer.cleanup_uploaded_repository()

            data = serializer.data
            return Response(
                data,
                status=HTTP_201_CREATED,
                headers={"Location": str(data[api_settings.URL_FIELD_NAME])},
            )

        queryset = (
            obj.component_set.filter_access(self.request.user)
            .prefetch_related("linked_component")
            .order_by("id")
        )
        page = self.paginate_queryset(queryset)

        serializer = ComponentSerializer(
            page, many=True, context={"request": request}, remove_fields=("project",)
        )

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Return categories for a project.",
        methods=["get"],
        responses=CategorySerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def categories(self, request: Request, **kwargs):
        obj = self.get_object()

        queryset = obj.category_set.order_by("id")
        page = self.paginate_queryset(queryset)

        serializer = CategorySerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Return statistics for a project.",
        methods=["get"],
        tags=["projects", "statistics"],
        responses=StatisticsSerializer,
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
    )
    def statistics(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer = StatisticsSerializer(obj, context={"request": request})

        return Response(serializer.data)

    @extend_schema(
        description="Return translation metrics for a project.",
        methods=["get"],
        tags=["projects", "metrics"],
        responses=OpenApiResponse(response=PROJECT_METRICS_RESPONSE_SCHEMA),
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, OpenMetricsRenderer),
    )
    def metrics(self, request: Request, **kwargs):
        project = self.get_object()
        data, timestamps = get_project_metrics_data(project, self.request.user)

        if request.accepted_renderer.format == "openmetrics":
            return Response(
                get_project_openmetrics_data(data, timestamps),
                content_type=OpenMetricsRenderer.response_content_type,
            )
        if request.accepted_renderer.format == "csv":
            return Response(get_project_metrics_csv_data(data))
        return Response(data)

    @extend_schema(
        description="Return statistics for all languages within a project.",
        methods=["get"],
        tags=["projects", "statistics"],
        responses=StatisticsSerializer(many=True),
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
        pagination_class=None,
    )
    def languages(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer = StatisticsSerializer(
            obj.stats.get_language_stats(), many=True, context={"request": request}
        )

        return Response(serializer.data)

    @extend_schema(
        description="Return a list of project changes.",
        methods=["get"],
        responses=ChangeSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def changes(self, request: Request, **kwargs):
        obj = self.get_object()

        queryset = Change.objects.last_changes(get_request_user(request), project=obj)
        queryset = ChangesFilterBackend().filter_queryset(request, queryset, self)
        page = self.paginate_queryset(queryset)
        if page is None:
            msg = "Changes endpoint requires pagination"
            raise RuntimeError(msg)
        page = Change.objects.preload_list(page)

        serializer = ChangeSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Return labels for a project.",
        methods=["get"],
        responses=LabelSerializer(many=True),
    )
    @extend_schema(
        description="Create a label for a project.",
        methods=["post"],
        request=LabelSerializer,
        responses={HTTP_201_CREATED: LabelSerializer},
    )
    @action(detail=True, methods=["get", "post"])
    def labels(self, request: Request, **kwargs):
        obj = self.get_object()

        if request.method == "POST":
            if not request.user.has_perm("project.edit", obj):
                self.permission_denied(request, "Can not create labels")
            with transaction.atomic():
                serializer = LabelSerializer(
                    data=request.data, context={"request": request, "project": obj}
                )
                serializer.is_valid(raise_exception=True)
                serializer.save(project=obj)
                return Response(
                    serializer.data,
                    status=HTTP_201_CREATED,
                )

        # GET request - return all labels for the project
        queryset = obj.label_set.all().order_by("id")
        page = self.paginate_queryset(queryset)
        serializer = LabelSerializer(page, many=True, context={"request": request})
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Delete a label from a project.",
        methods=["delete"],
        parameters=[OpenApiParameter("label_id", int, OpenApiParameter.PATH)],
    )
    @action(detail=True, methods=["delete"], url_path="labels/(?P<label_id>[0-9]+)")
    @transaction.atomic
    def delete_labels(self, request: Request, slug, label_id):
        obj = self.get_object()

        if not request.user.has_perm("project.edit", obj):
            self.permission_denied(request, "Can not delete labels")

        try:
            label = obj.label_set.get(id=label_id)
        except Label.DoesNotExist as error:
            msg = f"Label with ID {label_id} was not found in project {obj}"
            raise Http404(msg) from error

        label.delete()

        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        description="Return saved searches for a project.",
        methods=["get"],
        responses=SavedSearchSerializer(many=True),
    )
    @extend_schema(
        description="Create a saved search for a project.",
        methods=["post"],
        request=SavedSearchSerializer,
        responses={HTTP_201_CREATED: SavedSearchSerializer},
    )
    @action(detail=True, methods=["get", "post"], url_path="saved-searches")
    def saved_searches(self, request: Request, **kwargs):
        obj = self.get_object()

        if request.method == "POST":
            if not request.user.has_perm("project.edit", obj):
                self.permission_denied(request, "Can not create saved searches")
            with transaction.atomic():
                Project.objects.select_for_update(no_key=True).get(pk=obj.pk)
                serializer = SavedSearchSerializer(
                    data=request.data, context={"request": request, "project": obj}
                )
                serializer.is_valid(raise_exception=True)
                serializer.save(project=obj, user=None)
                return Response(serializer.data, status=HTTP_201_CREATED)

        queryset = obj.savedsearch_set.order_by("id")
        page = self.paginate_queryset(queryset)
        serializer = SavedSearchSerializer(
            page, many=True, context={"request": request, "project": obj}
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Delete a saved search from a project.",
        methods=["delete"],
        parameters=[OpenApiParameter("saved_search_id", int, OpenApiParameter.PATH)],
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path="saved-searches/(?P<saved_search_id>[0-9]+)",
    )
    @transaction.atomic
    def delete_saved_searches(self, request: Request, slug, saved_search_id):
        obj = self.get_object()

        if not request.user.has_perm("project.edit", obj):
            self.permission_denied(request, "Can not delete saved searches")

        try:
            saved_search = obj.savedsearch_set.get(id=saved_search_id)
        except SavedSearch.DoesNotExist as error:
            msg = (
                f"Saved search with ID {saved_search_id} was not found in project {obj}"
            )
            raise Http404(msg) from error

        saved_search.delete()

        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Install an add-on on a project",
        description=(
            "Requires permission to edit the project. The project comes from the URL. "
            "Configuration fields depend on the selected add-on."
        ),
        request=AddonSerializer,
        responses={HTTP_201_CREATED: AddonSerializer},
    )
    @action(detail=True, methods=["post"])
    def addons(self, request: Request, **kwargs):
        obj = self.get_object()

        if not request.user.has_perm("project.edit", obj):
            self.permission_denied(request, "Can not create addon")

        serializer = AddonSerializer(
            data=request.data, context={"request": request, "project": obj}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(project=obj)
        return Response(serializer.data, status=HTTP_201_CREATED)

    @extend_schema(
        summary="Create a project",
        description=(
            "Supply a workspace ID if creating the project in a specific workspace. "
            "The caller must be allowed to add projects there. When the caller "
            "lacks site-wide project creation permission, Weblate selects the only "
            "eligible workspace automatically and requires an explicit choice "
            "if more than one is eligible. Billing limits can restrict creation. "
            "Omit `access_control` to use the configured default."
        ),
    )
    def create(self, request: Request, *args, **kwargs):
        """Create a new project."""
        user = get_request_user(request)
        workspace_id = request.data.get("workspace")
        data = request.data
        if workspace_id:
            try:
                workspace_id = UUID(str(workspace_id))
            except ValueError as error:
                raise ValidationError({"workspace": "Must be a valid UUID."}) from error
            try:
                workspace = user.workspaces_with_perm("workspace.add_project").get(
                    pk=workspace_id
                )
            except Workspace.DoesNotExist:
                self.permission_denied(request, "Can not create projects")
            if "weblate.billing" in settings.INSTALLED_APPS and hasattr(
                workspace, "billing"
            ):
                # ruff: ignore[import-outside-top-level]
                from weblate.billing.models import Billing

                if not (
                    Billing.objects.filter(pk=workspace.billing.pk)
                    .for_user_within_limits(user)
                    .exists()
                ):
                    self.permission_denied(
                        request, "No valid billing found or limit exceeded."
                    )
        elif not user.has_perm("project.add"):
            if not user.workspaces_with_perm("workspace.add_project").exists():
                self.permission_denied(request, "Can not create projects")

            try:
                workspace = self.get_create_workspaces(request).get()
            except Workspace.DoesNotExist:
                self.permission_denied(
                    request, "No valid billing found or limit exceeded."
                )
            except Workspace.MultipleObjectsReturned as error:
                raise ValidationError(
                    {
                        "workspace": gettext(
                            "Specify a workspace when multiple workspaces can be used."
                        )
                    }
                ) from error
            data = request.data.copy()
            data["workspace"] = str(workspace.pk)
        self.request = request
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer) -> None:
        with transaction.atomic():
            billing = None
            workspace = serializer.validated_data.get("workspace")
            if "weblate.billing" in settings.INSTALLED_APPS and workspace:
                # ruff: ignore[import-outside-top-level]
                from weblate.billing.models import Billing

                try:
                    billing = Billing.objects.lock_project_creation(workspace.pk)
                except DjangoValidationError:
                    self.permission_denied(
                        self.request, "No valid billing found or limit exceeded."
                    )
            super().perform_create(serializer)
            serializer.instance.post_create(self.request.user, billing)

    def perform_update(self, serializer) -> None:
        # Omitting a boolean from a form-encoded PUT clears it.
        if any(
            serializer.validated_data.get(field, getattr(serializer.instance, field))
            != getattr(serializer.instance, field)
            for field in self.sensitive_fields
        ):
            self.check_sensitive_verification(self.request)
        rename_context = (
            nullcontext()
            if getattr(self, "_project_update_repo_locked", False)
            else locked_for_storage_move(serializer, ("slug",))
        )
        with rename_context, transaction.atomic():
            user = cast("User", self.request.user)
            user.clear_permissions_cache()
            if not user.has_perm("project.edit", serializer.instance):
                self.permission_denied(self.request, "Can not edit project")
            workspace = serializer.validated_data.get("workspace")
            if (
                "weblate.billing" in settings.INSTALLED_APPS
                and workspace is not None
                and workspace.pk != serializer.instance.workspace_id
            ):
                # ruff: ignore[import-outside-top-level]
                from weblate.billing.models import Billing

                try:
                    billing = Billing.objects.lock_project_creation(
                        workspace.pk,
                        source_workspace_id=serializer.instance.workspace_id,
                    )
                except DjangoValidationError as error:
                    raise ValidationError({"workspace": error.messages}) from error
                if not self.request.user.is_superuser and (
                    plan_error := get_project_move_plan_error(
                        serializer.instance,
                        billing,
                        access_control=serializer.validated_data.get("access_control"),
                    )
                ):
                    raise ValidationError({"workspace": plan_error})
            super().perform_update(serializer)

    def update(self, request: Request, *args, **kwargs):
        """Edit a project by a PUT request."""
        instance = self.get_object()
        if not request.user.has_perm("project.edit", instance):
            self.permission_denied(request, "Can not edit project")
        if isinstance(request.data, Mapping) and "slug" in request.data:
            # Match web rename's repository-before-row lock ordering.
            with locked_for_rename(instance):
                self._project_update_repo_locked = True
                return self._update_locked(request, *args, **kwargs)
        with transaction.atomic():
            # Settings-only updates need no repository lock.
            Project.objects.select_for_update(no_key=True).filter(
                pk=instance.pk
            ).exists()
            return self._update_locked(request, *args, **kwargs)

    def _update_locked(self, request: Request, *args, **kwargs):
        cast("User", request.user).clear_permissions_cache()
        current = self.get_object()
        if not request.user.has_perm("project.edit", current):
            self.permission_denied(request, "Can not edit project")
        return super().update(request, *args, **kwargs)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete a project."""
        instance = self.get_object()
        if not request.user.has_perm("project.edit", instance):
            self.permission_denied(request, "Can not delete project")
        try:
            validate_project_removal(instance)
        except DjangoValidationError as error:
            raise ValidationError(error.messages) from error
        task = project_removal.delay(instance.pk, request.user.pk)
        store_task_metadata(task.id, user_id=request.user.id)
        return Response(
            {
                "detail": "Project deletion scheduled.",
                "task_url": reverse("api:task-detail", kwargs={"pk": task.id}),
            },
            status=HTTP_202_ACCEPTED,
        )

    @extend_schema(
        description=(
            "Download all translation files in the project. The archive defaults "
            "to ZIP and can be limited to one language using language_code. "
            "The archive includes only translations for which the user has download "
            "permission, including component and language restrictions."
        ),
        methods=["get"],
        responses=binary_download_response_schema("Project translation download."),
        parameters=[
            OpenApiParameter(
                "format",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Archive format; defaults to zip. Use zip:CONVERSION to convert "
                    "files to a supported format."
                ),
            ),
            OpenApiParameter(
                "language_code",
                str,
                OpenApiParameter.QUERY,
                description="Include translations only for this language code.",
            ),
        ],
    )
    @action(detail=True, methods=["get"])
    def file(self, request: Request, **kwargs):
        instance = self.get_object()
        user = cast("User", request.user)
        requested_language = request.query_params.get("language_code", None)

        if requested_language:
            language = get_object_or_404(Language, code=requested_language)
            candidates = Translation.objects.filter(
                language=language, component__project=instance
            )
        else:
            candidates = Translation.objects.filter(component__project=instance)
        translations, components = prepare_download_scope(
            user,
            candidates,
            instance,
            fmt=request.GET.get("format"),
        )

        return download_multi(
            cast("AuthenticatedHttpRequest", request),
            translations.prefetch(),
            components,
            request.query_params.get("format", "zip"),
            name=instance.slug,
        )

    @extend_schema(
        description=(
            "Download all component translation files in the project for a specific "
            "language. The archive defaults to ZIP, and filter limits included "
            "components by a case-insensitive substring of their slug. The archive "
            "includes only translations for which the user has download permission."
        ),
        methods=["get"],
        responses=binary_download_response_schema(
            "Project translation download for a specific language."
        ),
        parameters=[
            OpenApiParameter(
                "format",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Archive format; defaults to zip. Use zip:CONVERSION to convert "
                    "files to a supported format."
                ),
            ),
            OpenApiParameter(
                name="language_code",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="Language code for the requested translations.",
            ),
            OpenApiParameter(
                name="filter",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Include components whose slugs contain this text, ignoring case.",
            ),
        ],
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"languages/(?P<language_code>[^/.]+)/file",
    )
    def language_file(self, request: Request, language_code: str, **kwargs):
        instance = self.get_object()
        user = cast("User", request.user)
        language = get_object_or_404(Language, code=language_code)
        translations, components = prepare_download_scope(
            user,
            Translation.objects.filter(language=language, component__project=instance),
            instance,
            fmt=request.GET.get("format"),
        )
        filterset = ComponentSlugFilter(
            request.query_params, queryset=components, request=request
        )
        if not filterset.is_valid():
            raise ValidationError(filterset.errors)
        components = filterset.qs
        translations = translations.filter(component__in=components)
        components = get_download_components(translations)

        return download_multi(
            cast("AuthenticatedHttpRequest", request),
            translations.prefetch(),
            components,
            request.query_params.get("format", "zip"),
            name=f"{instance.slug}-{language_code}",
        )

    @extend_schema(
        methods=["get"],
        responses=InstallationSerializer(many=True),
        description=(
            "List project translation service installations.\n\n"
            "Browser sessions require recent credential verification. "
            "An expired or missing verification returns HTTP 403."
        ),
    )
    @extend_schema(
        methods=["post"],
        request=InstallationSerializer,
        responses={HTTP_201_CREATED: InstallationSerializer},
        description=(
            "Create a project translation service installation.\n\n"
            "Browser sessions require recent credential verification. "
            "An expired or missing verification returns HTTP 403."
        ),
    )
    @action(
        detail=True,
        methods=["get", "post"],
        url_path="translation-services",
        pagination_class=None,
    )
    def machinery_settings(self, request: Request, **kwargs):
        """List or create project translation service installations."""
        project = self.get_object()

        if not request.user.has_perm("project.edit", project):
            self.permission_denied(
                request, "Can not retrieve/edit translation services configuration"
            )

        self.check_sensitive_verification(request)
        if request.method == "POST":
            data = request.data.copy()
            data["project"] = project.pk
            serializer = InstallationSerializer(
                data=data,
                context={"request": request},
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data, status=HTTP_201_CREATED)
        return Response(
            InstallationSerializer(
                MachineryInstallation.objects.filter(project=project).order_by("id"),
                many=True,
                context={"request": request},
            ).data
        )

    @extend_schema(
        description="Return project lock status.",
        methods=["get"],
        responses=ProjectLockSerializer,
    )
    @extend_schema(
        description="Set the lock status for all components in the project. Requires project edit permission.",
        methods=["post"],
        responses=ProjectLockSerializer,
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=LockRequestSerializer
    )
    def lock(self, request: Request, **kwargs):
        obj = self.get_object()

        if request.method == "POST":
            if not request.user.has_perm("project.edit", obj):
                raise PermissionDenied

            serializer = LockRequestSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            obj.do_lock(request.user, serializer.validated_data["lock"])

        return Response(data=ProjectLockSerializer(obj).data)

    @extend_schema(
        description="Return project language announcements.",
        methods=["get"],
        parameters=[OpenApiParameter("language_code", str, OpenApiParameter.PATH)],
        responses=AnnouncementSerializer(many=True),
    )
    @extend_schema(
        description="Create a project language announcement.",
        methods=["post"],
        parameters=[OpenApiParameter("language_code", str, OpenApiParameter.PATH)],
        responses={HTTP_201_CREATED: AnnouncementSerializer},
    )
    @action(
        detail=True,
        methods=["get", "post"],
        serializer_class=AnnouncementSerializer,
        url_path="languages/(?P<language_code>[^/.]+)/announcements",
    )
    def language_announcements(self, request: Request, language_code, **kwargs):
        obj = self.get_object()

        try:
            language = Language.objects.get(code=language_code)
        except Language.DoesNotExist as error:
            msg = "language_code"
            raise not_found_validation_error(msg, "Language") from error

        if not obj.has_language(language):
            msg = f"Project language with code {language_code}"
            raise not_found_http404(msg)

        return super()._announcements(ProjectLanguage(obj, language), request, **kwargs)

    @extend_schema(
        description="Delete a project language announcement.",
        methods=["delete"],
        parameters=[
            OpenApiParameter("language_code", str, OpenApiParameter.PATH),
            OpenApiParameter("announcement_id", int, OpenApiParameter.PATH),
        ],
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path="languages/(?P<language_code>[^/.]+)/announcements/(?P<announcement_id>[0-9]+)",
    )
    def language_delete_announcement(
        self, request: Request, language_code, announcement_id, **kwargs
    ):
        obj = self.get_object()

        try:
            language = Language.objects.get(code=language_code)
        except Language.DoesNotExist as error:
            msg = "language_code"
            raise not_found_validation_error(msg, "Language") from error

        if not obj.has_language(language):
            msg = f"Project language with code {language_code}"
            raise not_found_http404(msg)

        return super()._delete_announcement(
            ProjectLanguage(obj, language), request, announcement_id, **kwargs
        )

    @extend_schema(
        description="Return a list of project backups.",
        methods=["get"],
        responses=BackupSerializer(many=True),
    )
    @extend_schema(
        description="Create a new project backup.",
        methods=["post"],
        responses={
            HTTP_202_ACCEPTED: inline_serializer(
                "CreateBackupResponse",
                fields={
                    "detail": serializers.CharField(),
                    "task_url": serializers.URLField(),
                },
            )
        },
    )
    @action(detail=True, methods=["get", "post"])
    def backups(self, request: Request, **kwargs):
        obj = self.get_object()
        if not request.user.has_perm("project.edit", obj):
            raise PermissionDenied

        if request.method == "POST":
            task = create_project_backup.delay(obj.pk, request.user.pk)
            store_task_metadata(task.id, user_id=request.user.id)
            return Response(
                {
                    "detail": "Backup scheduled. It will be available soon.",
                    "task_url": reverse("api:task-detail", kwargs={"pk": task.id}),
                },
                status=HTTP_202_ACCEPTED,
            )
        return Response(
            data=BackupSerializer(list_backups(obj.pk), many=True).data,
            status=HTTP_200_OK,
        )

    @extend_schema(
        description="Download a project backup.",
        methods=["get"],
        operation_id="api_projects_backups_download_retrieve",
        parameters=[OpenApiParameter("backup", str, OpenApiParameter.PATH)],
        responses=binary_download_response_schema("Project backup download."),
    )
    @action(detail=True, methods=["get"], url_path="backups/(?P<backup>[0-9]+\\.zip)")
    def backups_download(self, request: Request, **kwargs):
        obj = self.get_object()
        if not request.user.has_perm("project.edit", obj):
            self.permission_denied(request, "Can not download backup")
        self.check_sensitive_verification(request)

        for backup in list_backups(obj.pk):
            if backup["name"] != kwargs["backup"]:
                continue
            response = self.download_file(backup["path"], "application/zip")
            add_never_cache_headers(response)
            return response
        msg = "Project backup"
        raise not_found_http404(msg)


@extend_schema_view(
    list=extend_schema(description="Return a list of translation components."),
    retrieve=extend_schema(
        description="Return information about translation component."
    ),
    partial_update=extend_schema(description="Edit a component by a PATCH request."),
    destroy=extend_schema(
        description="Delete a component.",
        responses=REMOVAL_RESPONSES,
        parameters=[
            DELETION_TRACKING_PARAMETER,
            OpenApiParameter(
                "delete_memory",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description=(
                    "Also delete project, workspace, and shared translation memory "
                    "created from the component."
                ),
            ),
        ],
        request=inline_serializer(
            name="ComponentDeleteRequest",
            fields={"delete_memory": serializers.BooleanField(required=False)},
        ),
    ),
)
class ComponentViewSet(
    MultipleFieldViewSet,
    UpdateModelMixin,
    DestroyModelMixin,
    ReportsMixin,
    AnnouncementsMixin,
):
    """Translation components API."""

    def get_ordering(self) -> tuple[str, str] | None:
        if self.action == "changes":
            return ("-timestamp", "-id")
        return None

    raw_urls: tuple[str, ...] = ("component-file",)
    raw_formats = ("zip", *(f"zip:{exporter}" for exporter in EXPORTERS))

    queryset = Component.objects.none()
    serializer_class = ComponentSerializer
    lookup_fields = ("project__slug", "slug")
    request: AuthenticatedRequest  # type: ignore[assignment]

    def get_queryset(self):
        return (
            Component.objects.prefetch(defer=False)
            .filter_access(self.request.user)
            .prefetch_related("source_language", "addon_set")
            .order_by("id")
        )

    def get_object(self):
        locked_instance = getattr(self, "_locked_component_instance", None)
        if locked_instance is not None:
            return locked_instance

        return super().get_object()

    def update(self, request: Request, *args, **kwargs):
        """Edit a component by a PUT or PATCH request."""
        instance = self.get_object()
        if not request.user.has_perm("component.edit", instance):
            self.permission_denied(request, "Can not edit component")
        with instance.locked_for_update(
            queryset=self.get_queryset()
        ) as locked_instance:
            self._locked_component_instance = locked_instance
            try:
                return super().update(request, *args, **kwargs)
            except ValidationError:
                # Model validation can configure a remote before rejecting a
                # different field. Restore the persisted component's remote.
                locked_instance.restore_repo_configuration()
                raise
            finally:
                self.__dict__.pop("_locked_component_instance", None)

    @extend_schema(
        description=(
            "Return information about VCS repository status. Requires VCS "
            "permission on the component that owns the repository, including "
            "when accessed through a linked component."
        ),
        methods=["get"],
        responses=RepositorySerializer,
    )
    @extend_schema(
        description=(
            "Perform given operation on the VCS repository. Requires the "
            "requested VCS permission on the component that owns the repository, "
            "including when accessed through a linked component."
        ),
        methods=["post"],
        responses=REPOSITORY_OPERATION_RESPONSES,
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=RepoRequestSerializer
    )
    def repository(self, request: Request, **kwargs):  # type: ignore[override]
        return super().repository(request, **kwargs)  # type: ignore[arg-type]

    @extend_schema(
        description="Return component lock status.",
        methods=["get"],
        responses=LockSerializer,
    )
    @extend_schema(
        description="Sets component lock status.",
        methods=["post"],
        responses=LockSerializer,
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=LockRequestSerializer
    )
    def lock(self, request: Request, **kwargs):
        obj = self.get_object()

        if request.method == "POST":
            if not request.user.has_perm("component.lock", obj):
                raise PermissionDenied

            serializer = LockRequestSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            obj.do_lock(request.user, serializer.validated_data["lock"])

        return Response(data=LockSerializer(obj).data)

    @extend_schema(
        description="Download base file for monolingual translations.",
        methods=["get"],
        responses=binary_download_response_schema("Monolingual base file download."),
    )
    @action(detail=True, methods=["get"])
    def monolingual_base(self, request: Request, **kwargs):
        obj = self.get_object()

        # Original files can carry contributor identities in their metadata
        if not request.user.has_perm(
            "translation.download", obj
        ) or not can_download_auxiliary_file(
            cast("User", request.user), obj, obj.template
        ):
            raise PermissionDenied

        with obj.effective_repo_component.repository.lock.read():
            if not obj.has_template():
                msg = "No template found!"
                raise Http404(msg)

            return self.download_file(
                obj.get_template_filename(),
                obj.template_store.mimetype(),
                component=obj,
            )

    @extend_schema(
        description="Download template file for new translations.",
        methods=["get"],
        responses=binary_download_response_schema(
            "Template download for new translations."
        ),
    )
    @action(detail=True, methods=["get"])
    def new_template(self, request: Request, **kwargs):
        obj = self.get_object()

        # Original files can carry contributor identities in their metadata
        if not request.user.has_perm(
            "translation.download", obj
        ) or not can_download_auxiliary_file(
            cast("User", request.user), obj, obj.new_base
        ):
            raise PermissionDenied

        if not obj.new_base:
            msg = "No file found!"
            raise Http404(msg)

        with obj.effective_repo_component.repository.lock.read():
            return self.download_file(
                obj.get_new_base_filename(), "application/binary", component=obj
            )

    @extend_schema(
        description="Return a list of translation objects in the given component.",
        methods=["get"],
        responses=ComponentTranslationSerializer(many=True),
    )
    @extend_schema(
        description="Create a new translation in the given component.",
        methods=["post"],
        request=TranslationCreateSerializer,
        responses={
            HTTP_201_CREATED: COMPONENT_TRANSLATION_RESPONSE_SERIALIZER,
            HTTP_202_ACCEPTED: SCHEDULED_OPERATION_SERIALIZER,
        },
    )
    @action(detail=True, methods=["get", "post"])
    def translations(self, request: Request, **kwargs):
        obj = self.get_object()

        if request.method == "POST":
            if not request.user.has_perm("translation.add", obj):
                self.permission_denied(request, "Can not create translation")
            input_serializer = TranslationCreateSerializer(
                data=request.data,
                context={"request": request, "component": obj},
            )
            input_serializer.is_valid(raise_exception=True)

            language_code = input_serializer.validated_data["language_code"]
            source_components = input_serializer.validated_data["from_component"]

            background = (
                input_serializer.validated_data["background"]
                and not settings.CELERY_TASK_ALWAYS_EAGER
            )
            if not obj.can_add_new_language(request.user, fast=background):
                self.permission_denied(request, message=obj.new_lang_error_message)
            if source_components and not request.user.has_perm("translation.auto", obj):
                self.permission_denied(request, "Can not auto translate")

            base_languages = obj.get_all_available_languages()
            if not request.user.has_perm("translation.add_more", obj):
                base_languages = base_languages.filter_for_add(obj.project)

            try:
                language = base_languages.get(code=language_code)
            except Language.DoesNotExist as error:
                message = f"Could not add {language_code!r}!"
                raise ValidationError({"language_code": message}) from error

            if obj.get_new_language_action(request.user, language) != "add":
                self.permission_denied(
                    request,
                    "This language requires maintainer approval. "
                    "Request it using the web interface.",
                )
            creation_permission = request.user.has_perm(
                "translation.add", Translation(component=obj, language=language)
            )
            if not creation_permission:
                self.permission_denied(
                    request,
                    getattr(
                        creation_permission, "reason", "Can not create translation"
                    ),
                )
            if not obj.can_add_new_language(
                request.user, fast=background, language=language
            ):
                self.permission_denied(request, message=obj.new_lang_error_message)

            if source_components:
                auto_permission = check_auto_translate_permission(
                    get_request_user(request),
                    Translation(component=obj, language=language),
                    "translate",
                )
                if not auto_permission:
                    self.permission_denied(
                        request,
                        getattr(auto_permission, "reason", "Can not auto translate"),
                    )

            source_ids = [component.pk for component in source_components]
            if background:
                task = create_translation.delay(
                    obj.pk, request.user.pk, language.pk, source_ids
                )
                return scheduled_operation_response(
                    request, task, "Translation creation scheduled."
                )

            translation = create_component_translation(
                obj, language, cast("AuthenticatedHttpRequest", request), source_ids
            )
            serializer = TranslationSerializer(
                translation, context={"request": request}, remove_fields=("component",)
            )

            return Response(data={"data": serializer.data}, status=HTTP_201_CREATED)

        queryset = obj.translation_set.prefetch().prefetch_plurals().order_by("id")
        page = self.paginate_queryset(queryset)

        # Prefetch workflow settings
        if page:
            page[0].component.project.project_languages.preload_workflow_settings()

        serializer = TranslationSerializer(
            prefetch_stats(page),
            many=True,
            context={"request": request},
            remove_fields=("component",),
        )

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="Install an add-on on a component",
        description=(
            "Requires permission to edit the component. The component comes from the URL. "
            "Configuration fields depend on the selected add-on."
        ),
        request=AddonSerializer,
        responses={HTTP_201_CREATED: AddonSerializer},
    )
    @action(detail=True, methods=["post"])
    def addons(self, request: Request, **kwargs):
        obj = self.get_object()

        if not request.user.has_perm("component.edit", obj):
            self.permission_denied(request, "Can not create addon")

        serializer = AddonSerializer(
            data=request.data, context={"request": request, "component": obj}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(component=obj)
        return Response(serializer.data, status=HTTP_201_CREATED)

    @extend_schema(
        description="Return paginated statistics for all translations within component.",
        methods=["get"],
        tags=["components", "statistics"],
        responses=StatisticsSerializer(many=True),
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
        pagination_class=LargePagination,
    )
    def statistics(self, request: Request, **kwargs):
        obj = self.get_object()

        queryset = obj.translation_set.all().prefetch_meta().order_by("id")
        page = self.paginate_queryset(queryset)

        serializer = StatisticsSerializer(
            prefetch_stats(page), many=True, context={"request": request}
        )

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Return a list of component changes.",
        methods=["get"],
        responses=ChangeSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def changes(self, request: Request, **kwargs):
        obj = self.get_object()

        queryset = Change.objects.last_changes(get_request_user(request), component=obj)
        queryset = ChangesFilterBackend().filter_queryset(request, queryset, self)
        page = self.paginate_queryset(queryset)
        if page is None:
            msg = "Changes endpoint requires pagination"
            raise RuntimeError(msg)
        page = Change.objects.preload_list(page)

        serializer = ChangeSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Return a list of component screenshots.",
        methods=["get"],
        responses=ScreenshotSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def screenshots(self, request: Request, **kwargs):
        obj = self.get_object()

        queryset = Screenshot.objects.filter(translation__component=obj).order_by("id")
        page = self.paginate_queryset(queryset)

        serializer = ScreenshotSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete a component."""
        instance = self.get_object()
        if not request.user.has_perm("component.edit", instance):
            self.permission_denied(request, "Can not delete component")
        try:
            validate_component_removal(instance.pk)
        except DjangoValidationError as error:
            raise ValidationError(error.messages) from error
        background = background_requested(request)
        task = component_removal.delay(
            instance.pk,
            request.user.pk,
            get_delete_memory_option(request),
        )
        if background and not settings.CELERY_TASK_ALWAYS_EAGER:
            return scheduled_operation_response(
                request, task, "Component deletion scheduled."
            )
        return Response(status=HTTP_204_NO_CONTENT)

    def add_link(self, request: Request, instance: Component):
        if not request.user.has_perm("component.edit", instance):
            self.permission_denied(request, "Can not edit component")

        serializer = ComponentLinkRequestSerializer(
            data=request.data,
            context={"request": request, "component": instance},
        )
        serializer.is_valid(raise_exception=True)

        project = serializer.validated_data["project"]
        category = serializer.validated_data["category"]

        _link, created = ComponentLink.objects.get_or_create(
            component=instance, project=project, defaults={"category": category}
        )
        if not created:
            msg = f"This component is already shared in {project}."
            raise ValidationError({"project_slug": msg})

        response_serializer = self.serializer_class(
            instance, context={"request": request}
        )
        return Response(
            data={"data": response_serializer.data}, status=HTTP_201_CREATED
        )

    @extend_schema(
        description="Return projects linked with a component.",
        methods=["get"],
        responses=ProjectSerializer(many=True),
    )
    @extend_schema(
        description="Associate project with a component.",
        methods=["post"],
        request=ComponentLinkRequestSerializer,
        responses={HTTP_201_CREATED: COMPONENT_LINK_RESPONSE_SERIALIZER},
    )
    @action(detail=True, methods=["get", "post"])
    def links(self, request: Request, **kwargs):
        instance = self.get_object()
        user = self.request.user
        if request.method == "POST":
            return self.add_link(request, instance)

        queryset = instance.links.order_by("id")
        if not user.has_perm("component.edit", instance):
            queryset = queryset.filter(pk__in=user.allowed_projects)
        page = self.paginate_queryset(queryset)

        serializer = ProjectSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Remove association of a project with a component.",
        methods=["delete"],
        parameters=[OpenApiParameter("project_slug", str, OpenApiParameter.PATH)],
    )
    @action(detail=True, methods=["delete"], url_path="links/(?P<project_slug>[^/.]+)")
    def delete_links(self, request: Request, project__slug, slug, project_slug):
        instance = self.get_object()
        if not request.user.has_perm("component.edit", instance):
            self.permission_denied(request, "Can not edit component")

        deleted, _ = ComponentLink.objects.filter(
            component=instance, project__slug=project_slug
        ).delete()
        if not deleted:
            msg = "Project not found"
            raise Http404(msg)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        description=(
            "Download translation files in the component for which the user "
            "has download permission, including language restrictions."
        ),
        methods=["get"],
        responses=binary_download_response_schema("Component translation download."),
        parameters=[
            OpenApiParameter(
                "format",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Archive format; defaults to zip. Use zip:CONVERSION to convert "
                    "files to a supported format."
                ),
            ),
        ],
    )
    @action(detail=True, methods=["get"])
    def file(self, request: Request, **kwargs):
        instance = self.get_object()
        try:
            translations, components = prepare_download_scope(
                cast("User", request.user),
                instance.translation_set.all(),
                instance,
                fmt=request.GET.get("format"),
            )
        except PermissionDenied:
            self.permission_denied(
                request, "Can not download all translations for the component"
            )

        requested_format = request.query_params.get("format", "zip")
        return download_multi(
            cast("AuthenticatedHttpRequest", request),
            translations.prefetch_meta(),
            components,
            requested_format,
            name=instance.full_slug.replace("/", "-"),
        )


@extend_schema_view(
    list=extend_schema(description="Return a list of memory results."),
    retrieve=extend_schema(description="Return information about a memory result."),
)
class MemoryViewSet(viewsets.ReadOnlyModelViewSet, DestroyModelMixin):
    """Memory API."""

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = Memory.objects.none()
    serializer_class = MemorySerializer
    filterset_class = MemoryFilter
    filter_backends = (filters.DjangoFilterBackend,)
    permission_classes = (IsAuthenticated,)
    comparer = Comparer()

    @cached_property
    def write_db_alias(self) -> str:
        # Keep delete authorization on the same database as the mutation.
        return router.db_for_write(Memory) or DEFAULT_DB_ALIAS

    def get_read_db_alias(self) -> str:
        if "memory_db" in settings.DATABASES:
            return "memory_db"
        return "default"

    def get_scoped_queryset(self, *, alias: str):
        user = cast("User", self.request.user)
        if not user.is_authenticated:
            return Memory.objects.none()

        if user.is_superuser or user.has_perm("memory.manage"):
            queryset = Memory.objects.using(alias).filter_scope(Q())
        else:
            queryset = Memory.objects.using(alias).visible_to_user(user, alias=alias)

        return queryset.prefetch_scopes().order_by("id")

    def get_queryset(self):
        alias = (
            self.write_db_alias
            if self.action == "destroy"
            else self.get_read_db_alias()
        )
        return self.get_scoped_queryset(alias=alias)

    def get_deletable_scope_ids(self, request: Request, instance: Memory) -> list[int]:
        scopes = instance.get_scope_list()
        user = cast("User", request.user)
        if user.is_superuser or user.has_perm("memory.manage"):
            return [scope.id for scope in scopes]

        component_scoped_ids = {
            scope.id
            for scope in scopes
            if scope.scope in {MemoryScope.SCOPE_PROJECT, MemoryScope.SCOPE_WORKSPACE}
        }
        accessible_project_or_workspace_scope_ids = set(
            MemoryScope.objects.using(self.write_db_alias)
            .filter(id__in=component_scoped_ids)
            .filter(MemoryQuerySet.get_component_access_query(user))
            .values_list("id", flat=True)
        )
        result = []
        for scope in scopes:
            if (
                scope.id in component_scoped_ids
                and scope.id not in accessible_project_or_workspace_scope_ids
            ):
                continue
            if scope.user_id == user.id:
                result.append(scope.id)
            elif scope.project_id:
                project = scope.project
                if project is not None and user.has_perm("memory.delete", project):
                    result.append(scope.id)
            elif scope.workspace_id:
                source_project = scope.source_project
                if (
                    source_project is not None
                    and user.has_perm("memory.delete", source_project)
                ) or (
                    scope.workspace is not None
                    and user.has_perm("memory.delete", scope.workspace)
                ):
                    result.append(scope.id)
        return result

    def destroy(self, request: Request, *args, **kwargs):
        """Delete a memory object."""
        instance = self.get_object()
        scope_ids = self.get_deletable_scope_ids(request, instance)
        if scope_ids:
            Memory.objects.using(self.write_db_alias).filter(
                pk=instance.pk
            ).delete_scope(Q(id__in=scope_ids), delete_legacy=False)
        else:
            self.permission_denied(request, "Can not delete memory entry")
        return Response(status=HTTP_204_NO_CONTENT)

    def get_language_from_query_param(self, param_name: str) -> Language:
        try:
            code = self.request.query_params[param_name]
        except MultiValueDictKeyError as error:
            raise ValidationError(
                {param_name: "This query parameter is required."}
            ) from error
        try:
            return Language.objects.get(code=code)
        except Language.DoesNotExist as error:
            raise not_found_validation_error(param_name, "Language") from error

    def get_lookup_languages(self) -> tuple[Language, Language]:
        source_language = self.get_language_from_query_param("source_language")
        target_language = self.get_language_from_query_param("target_language")
        return source_language, target_language

    def get_lookup_queryset(self):
        queryset = self.get_queryset()
        user = cast("User", self.request.user)
        can_manage_all = user.is_superuser or user.has_perm("memory.manage")

        project_slug = self.request.query_params.get("project")

        if project_slug:
            project_queryset = (
                Project.objects.all() if can_manage_all else user.allowed_projects
            )
            project = get_object_or_404(project_queryset, slug=project_slug)
            return Memory.objects.filter_type(
                user=user,
                access_user=user,
                project=project,
                use_shared=project.use_shared_tm,
                from_file=True,
                use_workspace=True,
            )

        return queryset

    def get_exact_matches(self, queryset, strings: list[str]) -> dict[str, Memory]:
        matches: dict[str, Memory] = {}
        exact_queryset = (
            queryset.filter(source__in=strings)
            .order_by("source", "-status", "id")
            .distinct("source")
        )
        for match in exact_queryset:
            matches[match.source] = match
        return matches

    def get_fuzzy_match(
        self,
        queryset,
        source_language: Language,
        target_language: Language,
        text: str,
        threshold: int = MACHINERY_DEFAULT_THRESHOLD,
    ):
        base = queryset.filter(
            source_language=source_language,
            target_language=target_language,
        )
        return base.get_best_fuzzy_match(
            text,
            lambda candidate: self.comparer.similarity(text, candidate.source),
            threshold=threshold,
        )

    def serialize_lookup_result(
        self, query: str, match: Memory | None
    ) -> MemoryLookupResultData:
        if match is None:
            return {"query": query, "match": None}

        exact = match.source == query
        quality = 100 if exact else self.comparer.similarity(query, match.source)
        return {
            "query": query,
            "match": {
                "id": match.id,
                "source": match.source,
                "target": match.target,
                "origin": match.origin,
                "exact": exact,
                "quality": quality,
            },
        }

    @extend_schema(
        description="Look up translation memory matches for the provided source strings.",
        request=MemoryLookupRequestSerializer,
        responses=MemoryLookupResultSerializer(many=True),
        filters=False,
        parameters=[
            OpenApiParameter(
                name="source_language",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Source language code.",
            ),
            OpenApiParameter(
                name="target_language",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Target language code.",
            ),
            OpenApiParameter(
                name="project",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Project slug filter.",
            ),
            OpenApiParameter(
                name="exact",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Return exact matches only and skip fuzzy matching.",
            ),
        ],
        methods=["post"],
    )
    @action(
        detail=False,
        methods=["post"],
        serializer_class=MemoryLookupRequestSerializer,
        filter_backends=[],
        filterset_class=None,
        pagination_class=None,
    )
    def lookup(self, request: Request, **kwargs):
        source_language, target_language = self.get_lookup_languages()
        query_serializer = MemoryLookupQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        serializer = MemoryLookupRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        queryset = self.get_lookup_queryset().filter(
            source_language=source_language,
            target_language=target_language,
        )
        queries = serializer.validated_data["strings"]
        exact_only = query_serializer.validated_data["exact"]
        exact_matches = self.get_exact_matches(queryset, queries)

        results = []
        for query in queries:
            match = exact_matches.get(query)
            if match is None and not exact_only:
                match = self.get_fuzzy_match(
                    queryset, source_language, target_language, query
                )
            results.append(self.serialize_lookup_result(query, match))

        response_serializer = MemoryLookupResultSerializer(results, many=True)
        return Response(response_serializer.data, status=HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(description="Return a list of translations."),
    retrieve=extend_schema(description="Return information about a translation."),
)
class TranslationViewSet(MultipleFieldViewSet, DestroyModelMixin, AnnouncementsMixin):
    """Translation components API."""

    def get_ordering(self) -> tuple[str, str] | None:
        if self.action == "changes":
            return ("-timestamp", "-id")
        return None

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = Translation.objects.none()
    serializer_class = TranslationSerializer
    lookup_fields = ("component__project__slug", "component__slug", "language__code")
    raw_urls = ("translation-file",)

    def get_queryset(self):
        return (
            Translation.objects.filter_access(self.request.user)
            .prefetch(defer_huge=False)
            .prefetch_related("component__source_language")
            .prefetch_related("component__addon_set")
            .prefetch_plurals()
            .order_by("id")
        )

    def paginate_queryset(self, queryset):
        result = super().paginate_queryset(queryset)
        if isinstance(queryset, TranslationQuerySet):
            result = prefetch_stats(result)
            processed: set[int] = set()
            for translation in result:
                project = translation.component.project
                if project.id in processed:
                    continue
                # Prefetch workflow settings
                project.project_languages.preload_workflow_settings()
                processed.add(project.id)
        return result

    @extend_schema(
        description=(
            "Return information about VCS repository status. Requires VCS "
            "permission on the owning component, even when this translation "
            "is accessed through a linked component. Language-limited "
            "permission is insufficient."
        ),
        methods=["get"],
        responses=RepositorySerializer,
    )
    @extend_schema(
        description=(
            "Perform given operation on the VCS repository. Requires the "
            "requested VCS permission on the owning component, even when "
            "accessed through a linked component. Language-limited permission "
            "is insufficient."
        ),
        methods=["post"],
        responses=REPOSITORY_OPERATION_RESPONSES,
    )
    @action(
        detail=True, methods=["get", "post"], serializer_class=RepoRequestSerializer
    )
    def repository(self, request: Request, **kwargs):  # type: ignore[override]
        return super().repository(request, **kwargs)  # type: ignore[arg-type]

    def get_translation_file_response(
        self, request: Request, obj: Translation, user: User
    ) -> HttpResponse:
        if obj.get_filename() is None:
            msg = "No translation file!"
            raise Http404(msg)
        if not user.has_perm("translation.download", obj):
            raise PermissionDenied
        query_format = request.query_params.get("format")
        fmt = self.format_kwarg or query_format
        query_string = request.GET.get("q", "")
        if query_string and not fmt:
            raise ValidationError({"q": "Query string is ignored without format"})
        try:
            parse_query(query_string)
        except SearchQueryError as error:
            raise ValidationError(
                {"q": f"Could not parse query string: {error}"}
            ) from error
        try:
            return download_translation_file(request, obj, fmt, query_string)
        except Http404 as error:
            if query_format is not None and self.format_kwarg is None:
                raise ValidationError({"format": str(error)}) from error
            raise

    @extend_schema(
        description=(
            "Download translation file. Without format, return the file as stored "
            "in the repository. With format, convert the file and optionally "
            "filter its strings using q. Requires download permission. Some "
            "conversion formats also require access to contributor identities."
        ),
        methods=["get"],
        responses={
            **binary_download_response_schema("Translation file download."),
            HTTP_304_NOT_MODIFIED: OpenApiResponse(
                description="The translation has not changed since the supplied date.",
            ),
        },
        parameters=[
            OpenApiParameter(
                "If-Modified-Since",
                str,
                OpenApiParameter.HEADER,
                description="Return 304 when the translation is unchanged since this HTTP date.",
            ),
            OpenApiParameter(
                "Last-Modified",
                str,
                OpenApiParameter.HEADER,
                response=[HTTP_200_OK],
                description="Last modification time as an HTTP date.",
            ),
            OpenApiParameter(
                "format",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Convert the stored translation file to this format. Without "
                    "format, return the file as stored in the repository."
                ),
            ),
            OpenApiParameter(
                "q",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Filter downloaded strings using a search query. Requires a "
                    "conversion format; otherwise a nonempty query is rejected."
                ),
            ),
        ],
    )
    @extend_schema(
        summary="Upload a translation file",
        description=(
            "Requires translation upload permission. For a raw file body, send "
            "`Content-Disposition` with a filename. Use multipart data to pass "
            "import settings alongside the file. The multipart `background` field "
            "takes precedence over the query parameter.\n\n"
            "A synchronous upload returns import counts. For a queued upload, "
            "poll `task_url` and inspect its result for import counts or an error "
            "description."
        ),
        methods=["post", "put"],
        request={
            "multipart/form-data": UploadRequestSerializer,
            "application/octet-stream": OpenApiTypes.BINARY,
        },
        parameters=[
            OpenApiParameter(
                "Content-Disposition",
                str,
                OpenApiParameter.HEADER,
                description=(
                    "Required for a raw file body. Include the filename, for "
                    "example `attachment; filename=messages.po`."
                ),
            ),
            OpenApiParameter(
                "background",
                bool,
                OpenApiParameter.QUERY,
                description=(
                    "Process a raw file upload in the background. The multipart "
                    "background field takes precedence. This temporary option "
                    "will be removed in 2027.1, when all uploads will run in the background."
                ),
            ),
        ],
        responses={
            HTTP_200_OK: UploadResultSerializer,
            HTTP_202_ACCEPTED: inline_serializer(
                "UploadTask",
                {
                    "detail": serializers.CharField(),
                    "task_url": serializers.URLField(),
                },
            ),
        },
        examples=[
            OpenApiExample(
                "Queued translation upload",
                value={
                    "detail": "Translation upload has been queued.",
                    "task_url": "https://example.com/api/tasks/2bda391b-0322-4557-8218-f5435f9dcc53/",
                },
                response_only=True,
                status_codes=[HTTP_202_ACCEPTED],
            ),
        ],
    )
    @action(
        detail=True,
        methods=["get", "put", "post"],
        parser_classes=(
            TranslationFileMultiPartParser,
            parsers.FormParser,
            parsers.FileUploadParser,
        ),
        serializer_class=UploadRequestSerializer,
    )
    def file(self, request: Request, **kwargs):
        obj = self.get_object()
        user = get_request_user(request)
        if request.method not in {"POST", "PUT"}:
            return self.get_translation_file_response(request, obj, user)

        if not (can_upload := user.has_perm("upload.perform", obj)):
            self.permission_denied(
                request,
                (
                    can_upload.reason
                    if isinstance(can_upload, PermissionResult)
                    else "Insufficient privileges for uploading."
                ),
            )

        if not isinstance(request.data, Mapping):
            msg = "Expected form data."
            raise ValidationError(msg)
        upload_data = dict(request.data.items())
        if "background" not in upload_data:
            upload_data["background"] = request.query_params.get("background", False)
        serializer = UploadRequestSerializer(data=upload_data)
        serializer.is_valid(raise_exception=True)
        serializer.check_perms(user, obj)

        data = serializer.validated_data

        if obj.get_filename() is None and data["method"] != "source":
            raise ValidationError(
                {"method": "No translation file, try using method=source."}
            )

        author_name = None
        author_email = None
        if request.user.has_perm("upload.authorship", obj):
            author_name = data.get("author_name")
            author_email = data.get("author_email")

        try:
            if data["background"]:
                task = queue_translation_upload(
                    obj,
                    user,
                    data["file"],
                    {
                        "conflicts": data["conflicts"],
                        "author_name": author_name,
                        "author_email": author_email,
                        "method": data["method"],
                        "fuzzy": data["fuzzy"],
                        "ignore_language": data["ignore_language"],
                    },
                )
                return Response(
                    {
                        "detail": "Translation upload has been queued.",
                        "task_url": reverse(
                            "api:task-detail", kwargs={"pk": task.id}, request=request
                        ),
                    },
                    status=HTTP_202_ACCEPTED,
                )
            not_found, skipped, accepted, total = obj.handle_upload(
                request,
                data["file"],
                data["conflicts"],
                author_name,
                author_email,
                data["method"],
                data["fuzzy"],
                ignore_language=data["ignore_language"],
            )
        except PluralFormsMismatchError as error:
            raise ValidationError(
                {"file": "Plural forms do not match the language."}
            ) from error
        except FileParseError as error:
            raise ValidationError(
                {
                    "file": get_upload_error_message(
                        error,
                        repo_urls=(obj.component.repo, obj.component.push),
                        extra_paths=(obj.component.full_path,),
                    )
                }
            ) from error
        except FailedCommitError as error:
            report_error("Upload error", project=obj.component.project)
            raise ValidationError(
                {
                    "file": get_upload_error_message(
                        error,
                        repo_urls=(obj.component.repo, obj.component.push),
                        extra_paths=(obj.component.full_path,),
                    )
                }
            ) from error
        except DatabaseError as error:
            report_error("Upload error", print_tb=True, project=obj.component.project)
            raise ValidationError(
                {
                    "file": get_upload_error_message(
                        error,
                        repo_urls=(obj.component.repo, obj.component.push),
                        extra_paths=(obj.component.full_path,),
                    )
                }
            ) from error
        except Exception as error:
            report_error("Upload error", print_tb=True, project=obj.component.project)
            raise ValidationError(
                {
                    "file": get_upload_error_message(
                        error,
                        repo_urls=(obj.component.repo, obj.component.push),
                        extra_paths=(obj.component.full_path,),
                    )
                }
            ) from error

        return Response(
            data={
                "not_found": not_found,
                "skipped": skipped,
                "accepted": accepted,
                "total": total,
                # Compatibility with older less detailed API
                "result": accepted > 0,
                "count": total,
            }
        )

    @extend_schema(
        description="Return detailed translation statistics.",
        methods=["get"],
        tags=["translations", "statistics"],
        responses=StatisticsSerializer,
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
    )
    def statistics(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer = StatisticsSerializer(obj, context={"request": request})

        return Response(serializer.data)

    @extend_schema(
        description="Return a list of translation changes.",
        methods=["get"],
        responses=ChangeSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def changes(self, request: Request, **kwargs):
        obj = self.get_object()

        queryset = Change.objects.last_changes(
            get_request_user(request), translation=obj
        )
        queryset = ChangesFilterBackend().filter_queryset(request, queryset, self)
        page = self.paginate_queryset(queryset)
        if page is None:
            msg = "Changes endpoint requires pagination"
            raise RuntimeError(msg)
        page = Change.objects.preload_list(page)

        serializer = ChangeSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Return a list of translation units.",
        methods=["get"],
        parameters=[UNIT_SEARCH_PARAMETER],
        responses=UnitSerializer(many=True),
    )
    @extend_schema(
        description="Add a new unit.",
        methods=["post"],
        request=NEW_UNIT_REQUEST_SERIALIZER,
        responses={HTTP_200_OK: UnitSerializer},
    )
    @action(detail=True, methods=["get", "post"])
    def units(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer_class: type[NewUnitSerializer]
        if obj.component.template:
            serializer_class = MonolingualUnitSerializer
        elif obj.is_source:
            serializer_class = BilingualSourceUnitSerializer
        else:
            serializer_class = BilingualUnitSerializer

        if request.method == "POST":
            if not (can_add := request.user.has_perm("unit.add", obj)):
                self.permission_denied(
                    request,
                    (
                        can_add.reason
                        if isinstance(can_add, PermissionResult)
                        else "Can not add unit"
                    ),
                )
            input_serializer = serializer_class(
                data=request.data, context={"translation": obj}
            )
            input_serializer.is_valid(raise_exception=True)

            if input_serializer.validated_data.get("state") == STATE_APPROVED:
                can_review = request.user.has_perm("unit.review", obj)
                if not can_review:
                    raise ValidationError(
                        {
                            "state": getattr(
                                can_review,
                                "reason",
                                gettext(
                                    "You do not have permission to approve strings."
                                ),
                            )
                        }
                    )

            try:
                unit = obj.add_unit(request, **input_serializer.as_kwargs())
            except DjangoValidationError as error:
                raise ValidationError(error.messages) from error
            except IntegrityError as error:
                raise ValidationError(
                    gettext("This string seems to already exist.")
                ) from error
            output_serializer = UnitSerializer(unit, context={"request": request})
            return Response(output_serializer.data, status=HTTP_200_OK)

        query_string = request.GET.get("q", "")
        try:
            parse_query(query_string)
        except SearchQueryError as error:
            msg = f"Could not parse query string: {error}"
            raise ValidationError({"q": msg}) from error

        queryset = (
            obj.unit_set.search(query_string, user=get_request_user(request))
            .order_by("id")
            .prefetch_api()
        )
        page = self.paginate_queryset(queryset)

        serializer = UnitSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Trigger automatic translation.",
        methods=["post"],
        request=AutoTranslateRequestSerializer,
        responses={
            HTTP_200_OK: AutoTranslateResponseSerializer,
            HTTP_202_ACCEPTED: AutoTranslateResponseSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def autotranslate(self, request: Request, **kwargs):
        translation = self.get_object()
        if not request.user.has_perm("translation.auto", translation):
            self.permission_denied(request, "Can not auto translate")
        if translation.component.locked:
            self.permission_denied(request, "Component is locked")

        autoform = AutoForm(translation.component, request.user, request.data)
        if not autoform.is_valid():
            errors: dict[str, str] = {}
            for field in autoform:
                for error in field.errors:
                    if field.name in errors:
                        errors[field.name] += f", {error}"
                    else:
                        errors[field.name] = str(error)
            raise ValidationError(errors)

        auto_permission = check_auto_translate_permission(
            request.user, translation, autoform.cleaned_data["mode"]
        )
        if not auto_permission:
            self.permission_denied(
                request,
                getattr(auto_permission, "reason", "Can not auto translate"),
            )

        background_serializer = AutoTranslateBackgroundSerializer(data=request.data)
        background_serializer.is_valid(raise_exception=True)
        if background_serializer.validated_data["background"]:
            return self.queue_autotranslate(request, translation, autoform)

        auto = AutoTranslate(
            user=get_request_user(request),
            translation=translation,
            q=autoform.cleaned_data["q"],
            mode=autoform.cleaned_data["mode"],
        )
        component = autoform.cleaned_data["component"]
        auto.perform(
            auto_source=autoform.cleaned_data["auto_source"],
            source_component_ids=(
                [component.pk] if hasattr(component, "pk") else [component]
            )
            if component
            else None,
            engines=autoform.cleaned_data["engines"],
            threshold=autoform.cleaned_data["threshold"],
        )

        result = sanitize_task_result(
            "",
            {
                "message": auto.get_message(),
                "errors": auto.get_errors(),
                "_error_details": auto.get_error_details(),
            },
            cast("User", request.user),
        )
        return Response(
            data={"details": result["message"], "errors": result["errors"]},
            status=HTTP_200_OK,
        )

    def queue_autotranslate(
        self, request: Request, translation: Translation, autoform: AutoForm
    ) -> Response:
        task = auto_translate.delay(
            translation_id=translation.id,
            user_id=request.user.id,
            mode=autoform.cleaned_data["mode"],
            q=autoform.cleaned_data["q"],
            auto_source=autoform.cleaned_data["auto_source"],
            source_component_id=autoform.cleaned_data["component"],
            engines=autoform.cleaned_data["engines"],
            threshold=autoform.cleaned_data["threshold"],
        )
        # Eager results are not stored in the result backend, so the task URL
        # would be useless.
        if settings.CELERY_TASK_ALWAYS_EAGER:
            result = sanitize_task_result(
                task.id, task.get(), cast("User", request.user)
            )
            return Response(
                data={"details": result["message"], "errors": result["errors"]},
                status=HTTP_200_OK,
            )
        store_task_metadata(
            task.id, translation_id=translation.id, user_id=request.user.id
        )
        return Response(
            data={
                "details": gettext("Automatic translation in progress"),
                "task_url": reverse(
                    "api:task-detail", kwargs={"pk": task.id}, request=request
                ),
            },
            status=HTTP_202_ACCEPTED,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "background",
                OpenApiTypes.BOOL,
                OpenApiParameter.QUERY,
                description=(
                    "By default (false), delete the translation before returning "
                    "204 No Content. Set to true to queue deletion and receive "
                    "202 Accepted and a task_url. Eager execution returns 204 No Content."
                ),
            )
        ],
        responses=REMOVAL_RESPONSES,
    )
    def destroy(self, request: Request, *args, **kwargs):
        """Delete a translation."""
        instance = self.get_object()
        if not request.user.has_perm("translation.delete", instance):
            self.permission_denied(request, "Can not delete translation")
        if background_requested(request) and not settings.CELERY_TASK_ALWAYS_EAGER:
            task = remove_translation.delay(instance.pk, request.user.pk)
            return scheduled_operation_response(
                request, task, "Translation deletion scheduled."
            )
        instance.remove(request.user)
        return Response(status=HTTP_204_NO_CONTENT)


@extend_schema_view(
    list=extend_schema(
        description="Return a list of all languages the user has access to."
    ),
    retrieve=extend_schema(description="Return information about a language."),
    update=extend_schema(
        description="Change the language parameters.",
        request=LanguageUpdateSerializer,
        responses=LanguageSerializer,
    ),
    partial_update=extend_schema(
        description="Change the language parameters.",
        request=LanguageUpdateSerializer,
        responses=LanguageSerializer,
    ),
)
class LanguageViewSet(viewsets.ModelViewSet):
    """Languages API."""

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = Language.objects.none()
    serializer_class = LanguageSerializer
    lookup_field = "code"

    def get_queryset(self):
        if self.request.user.has_perm("language.edit"):
            return Language.objects.order_by("id").prefetch()
        return Language.objects.have_translation().order_by("id").prefetch()

    def perm_check(self, request: Request) -> None:
        if not request.user.has_perm("language.edit"):
            self.permission_denied(request, "Can not manage languages")

    def update(self, request: Request, *args, **kwargs):
        """Change the language parameters."""
        self.perm_check(request)
        return super().update(request, *args, **kwargs)

    def create(self, request: Request, *args, **kwargs):
        """
        Create a new language.

        Requires the site-wide `language.add` permission.
        """
        if not request.user.has_perm("language.add"):
            self.permission_denied(request, "Can not create languages")
        return super().create(request, *args, **kwargs)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete the language."""
        self.perm_check(request)
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance: Language) -> None:
        try:
            with transaction.atomic(
                using=router.db_for_write(Language, instance=instance)
            ):
                super().perform_destroy(instance)
        except DjangoValidationError as error:
            raise ValidationError(error.messages) from error

    @extend_schema(
        description="Return statistics for a language.",
        methods=["get"],
        tags=["languages", "statistics"],
        responses=StatisticsSerializer,
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
    )
    def statistics(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer = StatisticsSerializer(obj, context={"request": request})

        return Response(serializer.data)


def suggestion_vote_response(request: Request, suggestion_pk: int) -> Response:
    suggestion = Suggestion.objects.filter(pk=suggestion_pk).load_votes().first()
    if suggestion is None:
        return Response(
            {"result": "accepted", "suggestion": None},
            status=HTTP_200_OK,
        )

    return Response(
        {
            "result": "voted",
            "suggestion": SuggestionSerializer(
                suggestion, context={"request": request}
            ).data,
        },
        status=HTTP_200_OK,
    )


@extend_schema_view(
    list=extend_schema(
        description="Return a list of translation units.",
        parameters=[UNIT_SEARCH_PARAMETER],
    ),
    retrieve=extend_schema(description="Return information about translation unit."),
    update=extend_schema(description="Perform full update on translation unit."),
    partial_update=extend_schema(
        description="Perform partial update on translation unit."
    ),
)
class UnitViewSet(viewsets.ReadOnlyModelViewSet, UpdateModelMixin, DestroyModelMixin):
    """Units API."""

    request: AuthenticatedRequest  # type: ignore[assignment]
    pagination_class = LargePagination

    def get_ordering(self) -> tuple[str, str] | None:
        if self.action == "suggestions":
            return ("-timestamp", "-id")
        return None

    queryset = Unit.objects.none()
    serializer_class = UnitWriteSerializer

    def update(self, request: Request, *args, **kwargs):
        # Model field validation compiles regex flags, so authorize the field
        # before DRF calls serializer.is_valid().
        if isinstance(request.data, Mapping) and "extra_flags" in request.data:
            unit = self.get_object()
            if not request.user.has_perm("meta:unit.flag", unit.translation):
                self.permission_denied(
                    request, "You do not have permission to edit string flags."
                )
        return super().update(request, *args, **kwargs)

    def get_serializer_class(self):
        """Get correct serializer based on action."""
        if self.action in {"list", "retrieve"}:
            return UnitSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        return (
            Unit.objects.filter_access(self.request.user)
            .prefetch()
            .prefetch_api()
            .order_by("id")
        )

    def filter_queryset(self, queryset):
        result = super().filter_queryset(queryset)
        query_string = self.request.GET.get("q", "")
        try:
            parse_query(query_string)
        except SearchQueryError as error:
            msg = f"Could not parse query string: {error}"
            raise ValidationError({"q": msg}) from error
        if query_string:
            result = result.search(query_string, user=get_request_user(self.request))
        return result

    @extend_schema(
        request=UnitSourceSerializer,
        responses=UnitSerializer,
        description="Edit the source string associated with a unit.",
    )
    @action(detail=True, methods=["post"], serializer_class=UnitSourceSerializer)
    def source(self, request, **kwargs):
        from weblate.trans.source_edit import edit_source  # ruff: ignore[import-outside-top-level]

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            unit = edit_source(
                self.get_object(), request.user, **serializer.validated_data
            )
        except DjangoValidationError as error:
            raise ValidationError(
                error.message_dict if hasattr(error, "message_dict") else error.messages
            ) from error
        except WeblateLockTimeoutError:
            raise LockedError(
                code="component-locked",
                detail="The component is busy. Please try again.",
            ) from None
        return Response(
            UnitSerializer(unit, context=self.get_serializer_context()).data
        )

    def perform_update(self, serializer) -> None:
        from weblate.trans.models.source import source_operation  # ruff: ignore[import-outside-top-level]

        # Rejected translation must not leave other updated attributes stored
        with (
            transaction.atomic(),
            source_operation(serializer.instance.translation.component),
        ):
            serializer.instance = get_object_or_404(
                Unit.objects.select_for_update(), pk=serializer.instance.pk
            )
            self._perform_unit_update(serializer)

    # ruff: ignore[complex-structure]
    def _perform_unit_update(self, serializer) -> None:
        data = serializer.validated_data
        do_translate = "target" in data or "state" in data
        do_source = "explanation" in data or "labels" in data
        unit = serializer.instance
        translation = unit.translation
        request = self.request
        user = request.user

        new_target = data.get("target", [])
        new_state = data.get("state", None)

        # Sanity and permission checks
        if do_source and (
            not unit.is_source or not user.has_perm("source.edit", translation)
        ):
            self.permission_denied(
                request, "Source strings properties can be set only on source strings"
            )

        if "extra_flags" in data and not user.has_perm("meta:unit.flag", translation):
            self.permission_denied(
                request, "You do not have permission to edit string flags."
            )

        if do_translate:
            new_target_copy = new_target[:]
            if new_target_copy != unit.adjust_plurals(new_target):
                raise ValidationError({"target": "Number of plurals does not match"})

            if unit.readonly:
                self.permission_denied(request, "The string is read-only.")
            if not new_target or new_state is None:
                msg = "Please provide both state and target for a partial update"
                raise ValidationError({"state": msg, "target": msg})

            if new_state in {STATE_NEEDS_CHECKING, STATE_NEEDS_REWRITING}:
                raise ValidationError({"state": "This state cannot be set manually."})

            if new_state not in {
                STATE_APPROVED,
                STATE_TRANSLATED,
                STATE_FUZZY,
                STATE_EMPTY,
            }:
                raise ValidationError({"state": "Invalid state"})

            if new_state == STATE_EMPTY and any(new_target):
                raise ValidationError(
                    {"state": "Can not use empty state with non empty target"}
                )

            if new_state != STATE_EMPTY and not any(new_target):
                raise ValidationError(
                    {"state": "Can not use non empty state with empty target"}
                )

            can_edit = user.has_perm("unit.edit", unit)
            if not can_edit:
                self.permission_denied(request, can_edit.reason)

            if new_state == STATE_APPROVED:
                can_review = user.has_perm("unit.review", translation)
                if not can_review:
                    raise ValidationError({"state": can_review.reason})

        # Update attributes
        if do_source:
            fields = ["explanation"]
            for name in fields:
                try:
                    setattr(unit, name, data[name])
                except KeyError:
                    continue
            if "labels" in data:
                unit.save_labels(data["labels"], user)
            unit.save(update_fields=fields)

        if "extra_flags" in data:
            # Autofixes and enforced checks must see the submitted flags,
            # including when the target and requested state have not changed.
            unit = Unit.objects.select_for_update().get(pk=unit.pk)
            unit.update_extra_flags(data["extra_flags"], user)
            serializer.instance = unit

        # Handle translate
        if do_translate:
            try:
                unit.translate(
                    user,
                    new_target,
                    new_state,
                    change_details={"explicit_approval": True}
                    if new_state == STATE_APPROVED
                    else None,
                )
            except TranslationTextTooLongError as error:
                # The limit can change after validating the serializer, for
                # example by the submitted extra_flags.
                raise ValidationError({"target": error.messages}) from error
            except Unit.DoesNotExist as error:
                # The unit can be removed by a concurrent component update between
                # the initial lookup and the locking re-fetch in Unit.translate()
                msg = "Unit was removed while processing the request"
                raise Http404(msg) from error

        if do_translate and "extra_flags" in data:
            # translate() sets the requested content state; restore flag-derived
            # read-only state and its checks after processing the new target.
            unit.update_state()
            unit.run_checks()
            unit.translation.invalidate_cache()

    def destroy(self, request: Request, *args, **kwargs):
        """Delete a translation unit."""
        obj = self.get_object()
        can_delete = request.user.has_perm("unit.delete", obj)
        if not can_delete:
            self.permission_denied(request, can_delete.reason)
        try:
            obj.translation.delete_unit(request, obj)
        except WeblateLockTimeoutError as error:
            if error.lock.scope == "repository":
                raise LockedError(
                    code="repository-locked",
                    detail=DELETE_UNIT_LOCKED_DETAIL,
                ) from None
            raise
        except FileParseError as error:
            obj.translation.component.update_import_alerts(delete=False)
            return Response(
                data={"error": f"Could not remove the string: {error}"},
                status=HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        description="List target translation units for the given source unit."
    )
    @action(detail=True, methods=["get"])
    def translations(self, request: Request, *args, **kwargs):
        unit = self.get_object()
        user = get_request_user(request)
        user.check_access_component(unit.translation.component)

        if not unit.is_source:
            raise NotSourceUnit

        translation_units = (
            unit.source_unit.unit_set.exclude(pk=unit.pk).prefetch().prefetch_full()
        )
        serializer = UnitSerializer(
            translation_units, many=True, context={"request": request}
        )
        return Response(serializer.data)

    @extend_schema(
        description="List screenshots associated with a unit.",
        methods=["get"],
        responses=ScreenshotSerializer(many=True),
    )
    @extend_schema(
        description="Associate screenshot with unit.",
        methods=["post"],
        responses=ScreenshotSerializer,
    )
    @action(
        detail=True,
        methods=["get", "post"],
        serializer_class=UnitScreenshotAssociationSerializer,
    )
    @transaction.atomic
    def screenshots(self, request: Request, **kwargs):
        unit = self.get_object()

        if request.method == "POST":
            if not request.user.has_perm("screenshot.edit", unit.translation):
                raise PermissionDenied

            # Validate through the serializer (not a manual int() coercion) so a
            # non-integral value such as 5.7 is rejected instead of silently
            # truncated to 5.
            request_serializer = self.get_serializer(data=request.data)
            request_serializer.is_valid(raise_exception=True)
            screenshot_id = request_serializer.validated_data["screenshot_id"]

            try:
                # select_for_update() serializes concurrent requests for the same
                # screenshot, so two racing POSTs can't both observe "not yet
                # associated" and both record a SCREENSHOT_ADDED change.
                screenshot = (
                    Screenshot.objects.filter_access(request.user)
                    .select_for_update(of=("self",))
                    .get(translation=unit.translation, pk=screenshot_id)
                )
            except Screenshot.DoesNotExist as error:
                msg = "screenshot_id"
                raise not_found_validation_error(msg, "Screenshot") from error

            # Idempotent: avoid creating a duplicate SCREENSHOT_ADDED change entry
            # when the association already exists (for example on a client retry).
            if not screenshot.units.filter(pk=unit.pk).exists():
                screenshot.add_unit(unit, user=request.user)
            serializer = ScreenshotSerializer(screenshot, context={"request": request})

            return Response(serializer.data, status=HTTP_200_OK)

        queryset = (
            Screenshot.objects.filter_access(request.user)
            .filter(units=unit)
            .select_related("translation__component__project", "translation__language")
            .prefetch_related("units")
            .order_by("id")
        )
        page = self.paginate_queryset(queryset)
        serializer = ScreenshotSerializer(page, many=True, context={"request": request})
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Remove screenshot association with unit.",
        methods=["delete"],
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path="screenshots/(?P<screenshot_id>[0-9]+)",
        serializer_class=ScreenshotSerializer,
    )
    @transaction.atomic
    def delete_screenshots(self, request: Request, pk, screenshot_id):
        unit = self.get_object()
        if not request.user.has_perm("screenshot.edit", unit.translation):
            raise PermissionDenied

        try:
            # select_for_update() serializes concurrent requests for the same
            # screenshot; see the screenshots() action above.
            screenshot = (
                Screenshot.objects.filter_access(request.user)
                .select_for_update(of=("self",))
                .get(translation=unit.translation, pk=screenshot_id)
            )
        except Screenshot.DoesNotExist as error:
            msg = "Screenshot"
            raise not_found_http404(msg) from error

        # Idempotent: only record SCREENSHOT_REMOVED when the unit was
        # actually associated, avoiding a false audit trail entry for a
        # no-op removal.
        if not screenshot.units.filter(pk=unit.pk).exists():
            return Response(status=HTTP_204_NO_CONTENT)
        screenshot.remove_unit(unit, user=request.user)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Add a comment to a translation unit",
        description=(
            "Requires permission to comment on the translation. Reporting a "
            "source string also requires permission to comment on the source translation."
        ),
        methods=["post"],
        request=CommentSerializer,
        responses={HTTP_201_CREATED: CommentSerializer},
    )
    @extend_schema(
        description="Return a list of comments on the unit.",
        methods=["get"],
        responses={200: CommentSerializer(many=True)},
    )
    @action(detail=True, methods=["get", "post"], serializer_class=CommentSerializer)
    def comments(self, request, *args, **kwargs):
        """List comments on a unit or add a new comment to a unit."""
        unit = self.get_object()
        user = request.user

        if request.method == "POST":
            if not user.has_perm("comment.add", unit.translation):
                self.permission_denied(request)

            serializer = CommentSerializer(
                data=request.data,
                context={
                    "unit": unit,
                    "request": request,
                },
            )
            serializer.is_valid(raise_exception=True)
            if serializer.validated_data["scope"] == "report" and (
                unit.effective_source_unit is None
                or not user.has_perm(
                    "comment.add", unit.effective_source_unit.translation
                )
            ):
                self.permission_denied(request)

            serializer.save()
            return Response(serializer.data, status=HTTP_201_CREATED)

        # If user doesn't have access to the unit, get_object will raise 404.
        qs = unit.comment_set.all().order_by("id")
        page = self.paginate_queryset(qs)
        serializer = CommentSerializer(page, context={"request": request}, many=True)
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Add a suggestion to the unit.",
        methods=["post"],
        request=SuggestionSerializer,
        responses={
            201: SuggestionSerializer,
            200: SuggestionVoteResultSerializer,
        },
    )
    @extend_schema(
        description="Return a list of suggestions on the unit.",
        methods=["get"],
        responses={200: SuggestionSerializer(many=True)},
    )
    @action(detail=True, methods=["get", "post"], serializer_class=SuggestionSerializer)
    def suggestions(self, request, *args, **kwargs):
        """List suggestions on a unit or add a new suggestion to a unit."""
        unit = self.get_object()
        user = request.user

        if request.method == "POST":
            suggestion_permission = user.has_perm("suggestion.add", unit)
            if not suggestion_permission:
                self.permission_denied(
                    request, getattr(suggestion_permission, "reason", None)
                )

            serializer = SuggestionSerializer(
                data=request.data,
                context={
                    "unit": unit,
                    "request": request,
                },
            )
            serializer.is_valid(raise_exception=True)
            suggestion = serializer.save()
            if serializer.add_result == SuggestionAddResult.VOTED:
                return suggestion_vote_response(request, suggestion.pk)

            if Suggestion.objects.filter(pk=suggestion.pk).exists():
                return Response(serializer.data, status=HTTP_201_CREATED)
            # The suggestion was removed after autoaccept
            return Response(
                {"result": "accepted", "suggestion": None},
                status=HTTP_200_OK,
            )

        qs = unit.suggestion_set.load_votes().select_related("user").order()
        page = self.paginate_queryset(qs)
        serializer = SuggestionSerializer(page, context={"request": request}, many=True)
        return self.get_paginated_response(serializer.data)


@extend_schema_view(
    list=extend_schema(description="Return a list of suggestions."),
    retrieve=extend_schema(description="Return information about a suggestion."),
)
class SuggestionViewSet(viewsets.ReadOnlyModelViewSet, DestroyModelMixin):
    """Suggestions API."""

    def get_ordering(self) -> tuple[str, str]:
        return ("-timestamp", "-id")

    queryset = Suggestion.objects.none()
    serializer_class = SuggestionSerializer
    pagination_class = LargePagination

    def get_queryset(self):
        return (
            Suggestion.objects.filter_access(self.request.user)
            .select_related("unit", "user", "unit__translation__component__project")
            .order_by("-timestamp", "-id")
            .load_votes()
        )

    @extend_schema(
        description=(
            "Delete a suggestion. Requires permission to delete it. A rejection "
            "reason and spam flag can be supplied in the request body."
        ),
        methods=["delete"],
        request=SuggestionDeleteRequestSerializer,
        responses={204: None},
    )
    def destroy(self, request: Request, *args, **kwargs):
        """Remove a suggestion."""
        suggestion = self.get_object()
        user = request.user
        if not user.has_perm("suggestion.delete", suggestion):
            self.permission_denied(request)

        serializer = SuggestionDeleteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        suggestion.delete_log(
            user,
            is_spam=data.get("is_spam", False),
            rejection_reason=data.get("rejection_reason", ""),
            old=suggestion.unit.target,
        )
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        description="Accept a suggestion.",
        methods=["post"],
        request=SuggestionAcceptRequestSerializer,
        responses={
            200: inline_serializer(
                "SuggestionActionResultSerializer", {"result": serializers.CharField()}
            )
        },
    )
    @action(detail=True, methods=["post"])
    def accept(self, request: Request, **kwargs):
        suggestion = self.get_object()
        from weblate.trans.models.source import source_operation  # ruff: ignore[import-outside-top-level]

        with source_operation(suggestion.unit.translation.component):
            suggestion.unit = get_object_or_404(
                Unit.objects.select_for_update(), pk=suggestion.unit_id
            )
            return self.accept_locked_suggestion(request, suggestion)

    def accept_locked_suggestion(
        self, request: Request, suggestion: Suggestion
    ) -> Response:
        unit = suggestion.unit
        user = request.user

        serializer = SuggestionAcceptRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        approve = serializer.validated_data["approve"]

        accept_permission = user.has_perm("suggestion.accept", unit)
        if not accept_permission:
            self.permission_denied(request, getattr(accept_permission, "reason", None))

        if approve:
            review_permission = user.has_perm("unit.review", unit)
            if not review_permission:
                self.permission_denied(
                    request, getattr(review_permission, "reason", None)
                )

        try:
            suggestion.accept(
                request,
                state=STATE_APPROVED if approve else STATE_TRANSLATED,
            )
        except TranslationTextTooLongError as error:
            raise ValidationError({"target": error.messages}) from error
        return Response(data={"result": "accepted"}, status=HTTP_200_OK)

    @extend_schema(
        description="Vote on a suggestion.",
        methods=["post"],
        request=SuggestionVoteRequestSerializer,
        responses={200: SuggestionVoteResultSerializer},
    )
    @action(detail=True, methods=["post"])
    def vote(self, request: Request, **kwargs):
        suggestion = self.get_object()
        unit = suggestion.unit
        user = request.user

        vote_permission = user.has_perm("suggestion.vote", unit)
        if not vote_permission:
            self.permission_denied(request, getattr(vote_permission, "reason", None))

        serializer = SuggestionVoteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        value = serializer.validated_data["value"]

        suggestion_pk = suggestion.pk
        suggestion.add_vote(request, value)

        return suggestion_vote_response(request, suggestion_pk)


@extend_schema_view(
    list=extend_schema(description="Return a list of screenshot string information."),
    retrieve=extend_schema(
        description="Return information about screenshot information."
    ),
    partial_update=extend_schema(
        description="Edit partial information about screenshot."
    ),
)
class ScreenshotViewSet(DownloadViewSet, viewsets.ModelViewSet):
    """Screenshots API."""

    queryset = Screenshot.objects.none()
    serializer_class = ScreenshotSerializer
    raw_urls = ("screenshot-file",)
    raw_formats = ()

    def get_queryset(self):
        queryset = Screenshot.objects.filter_access(self.request.user).order_by("id")
        if self.action in {"units", "delete_units", "update", "partial_update"}:
            # Serialize unit association changes and repository path edits.
            queryset = queryset.select_for_update(of=("self",))
        return queryset

    @extend_schema(
        description="Download the screenshot image.",
        methods=["get"],
        responses={
            (HTTP_200_OK, "application/binary"): OpenApiResponse(
                OpenApiTypes.BINARY, description="Screenshot image download."
            )
        },
    )
    @extend_schema(
        description="Replace the screenshot image using multipart data. Requires permission to edit the screenshot.",
        methods=["post", "put"],
        responses=BooleanResultSerializer,
    )
    @action(
        detail=True,
        methods=["get", "put", "post"],
        parser_classes=(
            parsers.MultiPartParser,
            parsers.FormParser,
            parsers.FileUploadParser,
        ),
        serializer_class=ScreenshotFileSerializer,
    )
    def file(self, request: Request, **kwargs):
        obj = self.get_object()
        if request.method not in {"POST", "PUT"}:
            # Read through the storage API, remote storage backends do not
            # provide a local path.
            try:
                handle = obj.image.open("rb")
            except FileNotFoundError as error:
                msg = "File not found"
                raise Http404(msg) from error
            return IncrementalFileResponse(
                handle,
                content_type="application/binary",
                as_attachment=True,
                filename=os.path.basename(obj.image.name),
            )

        if not request.user.has_perm("screenshot.edit", obj.translation):
            raise PermissionDenied

        serializer = ScreenshotFileSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        obj.image.save(
            serializer.validated_data["image"].name,
            serializer.validated_data["image"],
            save=False,
        )
        obj.save(update_fields=["image"])

        return Response(data={"result": True})

    @extend_schema(
        summary="Associate a source string with a screenshot",
        description="Requires permission to edit the screenshot. The unit must belong to the screenshot's translation.",
        request=association_request("ScreenshotUnitAssignment", "unit_id"),
        responses=ScreenshotSerializer,
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def units(self, request: Request, **kwargs):
        obj = self.get_object()

        if not request.user.has_perm("screenshot.edit", obj.translation):
            raise PermissionDenied

        if "unit_id" not in request.data:
            raise ValidationError({"unit_id": "This field is required."})

        field_name = "unit_id"
        try:
            unit = obj.translation.unit_set.get(pk=int(request.data[field_name]))
        except (TypeError, ValueError) as error:
            raise invalid_integer_error(field_name) from error
        except Unit.DoesNotExist as error:
            raise not_found_validation_error(field_name, "Unit") from error

        if not obj.units.filter(pk=unit.pk).exists():
            obj.add_unit(unit, user=request.user)
        serializer = ScreenshotSerializer(obj, context={"request": request})

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        description="Remove source string association with screenshot.",
        methods=["delete"],
    )
    @action(detail=True, methods=["delete"], url_path="units/(?P<unit_id>[0-9]+)")
    @transaction.atomic
    def delete_units(self, request: Request, pk, unit_id):
        obj = self.get_object()
        if not request.user.has_perm("screenshot.edit", obj.translation):
            raise PermissionDenied

        try:
            unit = obj.translation.unit_set.get(pk=unit_id)
        except Unit.DoesNotExist as error:
            msg = "Unit"
            raise not_found_http404(msg) from error
        if obj.units.filter(pk=unit.pk).exists():
            obj.remove_unit(unit, user=request.user)
        return Response(status=HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Upload a screenshot",
        description=(
            "Requires permission to add screenshots to the selected translation. "
            "Setting a repository filename also requires repository access."
        ),
        request={"multipart/form-data": ScreenshotCreateRequestSerializer},
        responses={HTTP_201_CREATED: ScreenshotCreateSerializer},
    )
    def create(self, request: Request, *args, **kwargs):
        """Create a new screenshot."""
        user = cast("User", request.user)
        required_params = ["project_slug", "component_slug", "language_code"]
        for param in required_params:
            if param not in request.data:
                raise ValidationError({param: "This field is required."})

        try:
            translation = Translation.objects.filter_access(user).get(
                component__project__slug=request.data["project_slug"],
                component__slug=request.data["component_slug"],
                language__code=request.data["language_code"],
            )
        except Translation.DoesNotExist as error:
            raise ValidationError(
                dict.fromkeys(required_params, "Translation not found.")
            ) from error

        if not user.has_perm("screenshot.add", translation):
            self.permission_denied(request, "Can not add screenshot.")

        with transaction.atomic():
            serializer = ScreenshotCreateSerializer(
                data=request.data,
                context={"request": request, "translation": translation},
            )
            serializer.is_valid(raise_exception=True)
            instance = serializer.save(translation=translation, user=user)

            instance.change_set.create(
                action=ActionEvents.SCREENSHOT_UPLOADED,
                user=user,
                target=instance.name,
            )

            for unit in instance.units.all():
                instance.change_set.create(
                    action=ActionEvents.SCREENSHOT_ADDED,
                    user=user,
                    target=instance.name,
                    unit=unit,
                )

            return Response(serializer.data, status=HTTP_201_CREATED)

    @transaction.atomic
    def update(self, request: Request, *args, **kwargs):
        """Edit full information about screenshot."""
        instance = self.get_object()
        if not request.user.has_perm("screenshot.edit", instance.translation):
            self.permission_denied(request, "Can not edit screenshot.")
        serializer = self.get_serializer(
            instance, data=request.data, partial=kwargs.get("partial", False)
        )
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete screenshot."""
        instance = self.get_object()
        if not request.user.has_perm("screenshot.delete", instance.translation):
            self.permission_denied(request, "Can not delete screenshot.")
        return super().destroy(request, *args, **kwargs)


class ChangeFilter(filters.FilterSet):
    timestamp = filters.IsoDateTimeFromToRangeFilter()
    action = filters.MultipleChoiceFilter(choices=ActionEvents.choices)
    user = filters.CharFilter(field_name="user__username")

    class Meta:
        model = Change
        fields = ("action", "user", "timestamp")


class ChangesFilterBackend(filters.DjangoFilterBackend):
    def filter_queryset(self, request, queryset, view):
        if request.query_params.get("user"):
            queryset = filter_contributor_changes(queryset, request.user)
        return super().filter_queryset(request, queryset, view)

    def get_filterset_class(self, view, queryset=None):
        return ChangeFilter


@extend_schema_view(
    list=extend_schema(description="Return a list of translation changes."),
    retrieve=extend_schema(
        description="Return information about a translation change."
    ),
)
class ChangeViewSet(viewsets.ReadOnlyModelViewSet):
    """Changes API."""

    def get_ordering(self) -> tuple[str, str]:
        return ("-timestamp", "-id")

    request: AuthenticatedRequest  # type: ignore[assignment]
    queryset = Change.objects.none()
    serializer_class = ChangeSerializer
    filter_backends = (ChangesFilterBackend,)

    def get_queryset(self):
        return Change.objects.last_changes(self.request.user)

    def paginate_queryset(self, queryset):
        result = super().paginate_queryset(queryset)
        return Change.objects.preload_list(result)


@extend_schema_view(
    list=extend_schema(description="Return a list of component lists."),
    retrieve=extend_schema(description="Return information about component list."),
    partial_update=extend_schema(description="Change the component list parameters."),
)
class ComponentListViewSet(SensitiveSessionVerificationMixin, viewsets.ModelViewSet):
    """Component lists API."""

    queryset = ComponentList.objects.none()
    serializer_class = ComponentListSerializer
    lookup_field = "slug"
    request: AuthenticatedRequest  # type: ignore[assignment]

    def get_queryset(self):
        component_queryset = Component.objects.select_related("project")
        if not self.request.user.has_perm("componentlist.edit"):
            component_queryset = component_queryset.filter_access(self.request.user)
        return (
            ComponentList.objects.filter_access(self.request.user)
            .prefetch_related(
                Prefetch("components", queryset=component_queryset),
                "autocomponentlist_set",
            )
            .order_by("id")
        )

    def perm_check(self, request: Request) -> None:
        if not request.user.has_perm("componentlist.edit"):
            self.permission_denied(request, "Can not manage component lists")
        self.check_sensitive_verification(request)

    def update(self, request: Request, *args, **kwargs):
        """Change the component list parameters."""
        self.perm_check(request)
        return super().update(request, *args, **kwargs)

    def create(self, request: Request, *args, **kwargs):
        """Create a new component list."""
        self.perm_check(request)
        return super().create(request, *args, **kwargs)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete the component list."""
        self.perm_check(request)
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance: ComponentList) -> None:
        try:
            with transaction.atomic(
                using=router.db_for_write(ComponentList, instance=instance)
            ):
                super().perform_destroy(instance)
        except DjangoValidationError as error:
            raise ValidationError(error.messages) from error

    @extend_schema(
        description="Associate an accessible component with a component list the caller can edit.",
        methods=["post"],
        request=association_request("ComponentListAssignment", "component_id"),
    )
    @extend_schema(
        description="List accessible components in a component list.",
        methods=["get"],
        responses=ComponentSerializer(many=True),
    )
    @action(detail=True, methods=["post", "get"])
    def components(self, request: Request, **kwargs):
        obj = self.get_object()
        if request.method == "POST":
            self.perm_check(request)

            if "component_id" not in request.data:
                raise ValidationError({"component_id": "This field is required."})

            field_name = "component_id"
            try:
                component = Component.objects.filter_access(self.request.user).get(
                    pk=int(request.data[field_name]),
                )
            except (TypeError, ValueError) as error:
                raise invalid_integer_error(field_name) from error
            except Component.DoesNotExist as error:
                raise not_found_validation_error(field_name, "Component") from error

            obj.components.add(component)
            serializer = self.serializer_class(obj, context={"request": request})

            return Response(serializer.data, status=HTTP_200_OK)

        queryset = (
            obj.components.filter_access(self.request.user).prefetch().order_by("id")
        )
        page = self.paginate_queryset(queryset)

        serializer = ComponentSerializer(page, many=True, context={"request": request})

        return self.get_paginated_response(serializer.data)

    @extend_schema(
        description="Disassociate a component from the component list.",
        methods=["delete"],
        parameters=[OpenApiParameter("component_slug", str, OpenApiParameter.PATH)],
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path="components/(?P<component_slug>[^/.]+)",
    )
    def delete_components(self, request: Request, slug, component_slug):
        obj = self.get_object()
        self.perm_check(request)

        try:
            component = obj.components.get(slug=component_slug)
        except Component.DoesNotExist as error:
            msg = "Component"
            raise not_found_http404(msg) from error
        obj.components.remove(component)
        return Response(status=HTTP_204_NO_CONTENT)


@extend_schema_view(
    list=extend_schema(description="List available categories."),
    create=extend_schema(description="Create a new category."),
    retrieve=extend_schema(description="Return information about a category."),
    partial_update=extend_schema(
        description="Edit partial information about a category."
    ),
    destroy=extend_schema(
        description="Delete a category.",
        responses=REMOVAL_RESPONSES,
        parameters=[
            DELETION_TRACKING_PARAMETER,
            OpenApiParameter(
                "delete_memory",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description=(
                    "Also delete project, workspace, and shared translation memory "
                    "created from components in the category."
                ),
            ),
        ],
        request=inline_serializer(
            name="CategoryDeleteRequest",
            fields={"delete_memory": serializers.BooleanField(required=False)},
        ),
    ),
)
class CategoryViewSet(viewsets.ModelViewSet, ReportsMixin, AnnouncementsMixin):
    """Category API."""

    queryset = Category.objects.none()
    serializer_class = CategorySerializer
    lookup_field = "pk"
    request: AuthenticatedRequest  # type: ignore[assignment]

    def create(self, request: Request, *args, **kwargs):
        # Resolve the project and authorize it before validating check_flags.
        if not isinstance(request.data, Mapping):
            return super().create(request, *args, **kwargs)
        serializer = self.get_serializer(data=request.data)
        try:
            project = serializer.fields["project"].run_validation(
                request.data.get("project", empty)
            )
        except ValidationError as error:
            raise ValidationError({"project": error.detail}) from error
        if not request.user.has_perm("project.edit", project):
            self.permission_denied(request, "Can not manage categories in this project")
        return super().create(request, *args, **kwargs)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Category.objects.none()
        return Category.objects.filter(
            project__in=self.request.user.allowed_projects
        ).order_by("id")

    def perm_check(self, request: Request, instance) -> None:
        if not request.user.has_perm("project.edit", instance):
            self.permission_denied(request, "Can not manage categories")

    def update(self, request: Request, *args, **kwargs):
        """Edit full information about category."""
        self.perm_check(request, self.get_object())
        return super().update(request, *args, **kwargs)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete category."""
        instance = self.get_object()
        self.perm_check(request, instance)
        try:
            validate_category_removal(instance)
        except DjangoValidationError as error:
            raise ValidationError(error.messages) from error
        background = background_requested(request)
        task = category_removal.delay(
            instance.pk,
            request.user.pk,
            get_delete_memory_option(request),
        )
        if background and not settings.CELERY_TASK_ALWAYS_EAGER:
            return scheduled_operation_response(
                request, task, "Category deletion scheduled."
            )
        return Response(status=HTTP_204_NO_CONTENT)

    def perform_create(self, serializer) -> None:
        """Create a new category."""
        if not self.request.user.has_perm(
            "project.edit", serializer.validated_data["project"]
        ):
            self.permission_denied(
                self.request, "Can not manage categories in this project"
            )
        try:
            serializer.save()
        except DjangoValidationError as error:
            # The category tree was changed since validating the request
            raise ValidationError(
                error.message_dict if hasattr(error, "message_dict") else error.messages
            ) from error

    def perform_update(self, serializer) -> None:
        with locked_for_storage_move(serializer, ("slug", "project", "category")):
            user = cast("User", self.request.user)
            user.clear_permissions_cache()
            if not user.has_perm(
                "project.edit", serializer.instance.project
            ) or not user.has_perm(
                "project.edit",
                serializer.validated_data.get("project", serializer.instance.project),
            ):
                self.permission_denied(
                    self.request, "Can not manage categories in this project"
                )
            try:
                serializer.save()
            except DjangoValidationError as error:
                # The category tree may have changed since request validation.
                raise ValidationError(
                    error.message_dict
                    if hasattr(error, "message_dict")
                    else error.messages
                ) from error

    @extend_schema(
        description="""Return statistics for a category.""",
        methods=["get"],
        tags=["categories", "statistics"],
        responses=StatisticsSerializer,
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=(*api_settings.DEFAULT_RENDERER_CLASSES, FlatJsonRenderer),
    )
    def statistics(self, request: Request, **kwargs):
        obj = self.get_object()

        serializer = StatisticsSerializer(obj, context={"request": request})

        return Response(serializer.data)


def get_project_metrics_data(
    project: Project, user: User
) -> tuple[
    dict[str, dict[str, dict[str, int | float | str]]],
    dict[str, dict[str, int | float]],
]:
    result: dict[str, dict[str, dict[str, int | float | str]]] = {}
    timestamps: dict[str, dict[str, int | float]] = {}
    components = list(project.get_child_components_access(user))
    component_paths = {
        component.pk: "/".join(component.get_url_path()[1:])
        for component in components
        if component.pk is not None
    }
    for link in ComponentLink.objects.filter(
        project=project, component_id__in=component_paths
    ).select_related(
        "component",
        "category",
        "category__category",
        "category__category__category",
    ):
        component_paths[link.component_id] = "/".join(
            (
                *(
                    link.category.get_url_path()[1:]
                    if link.category is not None
                    else ()
                ),
                link.component.slug,
            )
        )

    path_counts = Counter(component_paths.values())
    component_paths = {
        component_id: (f"{path}@{component_id}" if path_counts[path] > 1 else path)
        for component_id, path in component_paths.items()
    }
    translations = (
        Translation.objects.filter(component_id__in=component_paths).prefetch().order()
    )
    for translation in iter_prefetch_stats(translations):
        component = component_paths[translation.component_id]
        values: dict[str, int | float | str] = {
            "name": translation.language.name,
        }
        values.update(
            {
                name: cast("int | float", getattr(translation.stats, source))
                for name, source, _help_text, _type in PROJECT_METRIC_DEFINITIONS
            }
        )
        result.setdefault(component, {})[translation.language.code] = values
        timestamps.setdefault(component, {})[translation.language.code] = cast(
            "int | float", translation.stats.stats_timestamp
        )
    return result, timestamps


def get_project_metrics_csv_data(
    data: Mapping[str, Mapping[str, Mapping[str, int | float | str]]],
) -> list[dict[str, int | float | str]]:
    return [
        {
            "component": component,
            "language": language,
            "name": values["name"],
            "metric": metric,
            "value": values[metric],
        }
        for component, languages in data.items()
        for language, values in languages.items()
        for metric, _source, _help_text, _type in PROJECT_METRIC_DEFINITIONS
    ]


def get_project_openmetrics_data(
    data: Mapping[str, Mapping[str, Mapping[str, int | float | str]]],
    timestamps: Mapping[str, Mapping[str, int | float]],
) -> list[OpenMetricsMetric]:
    result = [
        OpenMetricsMetric(
            name="weblate_translation_info",
            help_text="Translation information.",
            metric_type="gauge",
            samples=tuple(
                OpenMetricsSample(
                    value=1,
                    labels={
                        "component": component,
                        "language": language,
                        "name": cast("str", values["name"]),
                    },
                )
                for component, languages in data.items()
                for language, values in languages.items()
            ),
        )
    ]
    result.extend(
        OpenMetricsMetric(
            name=f"weblate_{PROJECT_OPENMETRICS_NAMES.get(metric, metric)}",
            help_text=help_text,
            metric_type="gauge",
            samples=tuple(
                OpenMetricsSample(
                    value=cast("int | float", values[metric]),
                    labels={"component": component, "language": language},
                )
                for component, languages in data.items()
                for language, values in languages.items()
            ),
        )
        for metric, _source, help_text, _type in PROJECT_METRIC_DEFINITIONS
    )
    result.append(
        OpenMetricsMetric(
            name="weblate_last_update_timestamp",
            help_text="Unix timestamp of last statistics update.",
            metric_type="gauge",
            samples=tuple(
                OpenMetricsSample(
                    value=timestamp,
                    labels={"component": component, "language": language},
                )
                for component, languages in timestamps.items()
                for language, timestamp in languages.items()
            ),
        )
    )
    return result


class Activity(APIView):
    """Daily global activity and recently active accessible projects."""

    permission_classes = (IsAuthenticated,)
    serializer_class = ActivitySerializer

    @extend_schema(responses=ActivitySerializer)
    def get(self, request: Request):
        projects = [
            project
            for project in iter_prefetch_stats(
                get_request_user(request).allowed_projects.order_by("pk")
            )
            if project.stats.last_changed is not None
            and project.stats.recent_changes > 0
        ]
        projects.sort(key=lambda project: project.stats.last_changed, reverse=True)
        serializer = ActivitySerializer(
            {
                "daily_activity": MetricsWrapper(
                    None, Metric.SCOPE_GLOBAL, 0
                ).daily_activity,
                "projects": projects[:10],
            },
            context={"request": request},
        )
        return Response(serializer.data)


class Metrics(APIView):
    """Metrics view for monitoring."""

    permission_classes = (IsAuthenticated,)
    renderer_classes = (*api_settings.DEFAULT_RENDERER_CLASSES, OpenMetricsRenderer)
    serializer_class = MetricsSerializer

    # pylint: disable-next=redefined-builtin
    def get(self, request: Request, format=None):  # ruff: ignore[builtin-parameter-shadowing]
        """Return server metrics."""
        data = get_server_metrics_data()
        if request.accepted_renderer.format == "openmetrics":
            return Response(
                get_server_openmetrics_data(data),
                content_type=OpenMetricsRenderer.response_content_type,
            )
        return Response(data)


class Search(APIView):
    """Site-wide search endpoint."""

    serializer_class = SearchResultSerializer
    request: AuthenticatedRequest  # type: ignore[assignment]

    @extend_schema(
        operation_id="api_search_retrieve",
        parameters=[
            OpenApiParameter(
                name="q",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Search query.",
            )
        ],
        responses=SearchResultSerializer(many=True),
    )
    # pylint: disable-next=redefined-builtin
    def get(self, request: Request, format=None):  # ruff: ignore[builtin-parameter-shadowing]
        """Return site-wide search results as a list."""
        user = self.request.user
        projects = user.allowed_projects
        components = Component.objects.filter_access(user)
        category = Category.objects.filter(project__in=projects)
        results: list[dict[str, str]] = []
        query = request.GET.get("q")
        if query and "\x00" not in query:
            results.extend(
                {
                    "url": project.get_absolute_url(),
                    "name": project.name,
                    "category": gettext("Project"),
                }
                for project in projects.search(query).order()[:5]
            )
            results.extend(
                {
                    "url": category.get_absolute_url(),
                    "name": str(category),
                    "category": gettext("Category"),
                }
                for category in category.search(query).order()[:5]
            )
            results.extend(
                {
                    "url": component.get_absolute_url(),
                    "name": str(component),
                    "category": gettext("Component"),
                }
                for component in components.search(query).order()[:5]
            )
            if user.is_authenticated and can_browse_users(user):
                user_queryset = User.objects.filter_search_access(user)
                results.extend(
                    {
                        "url": search_user.get_absolute_url(),
                        "name": search_user.username,
                        "category": gettext("User"),
                    }
                    for search_user in user_queryset.search(
                        query, parser="plain"
                    ).order()[:5]
                )
            results.extend(
                {
                    "url": language.get_absolute_url(),
                    "name": language.name,
                    "category": gettext("Language"),
                }
                for language in Language.objects.search(query).order()[:5]
            )

        serializer = self.serializer_class(results, many=True)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        description="List stored reports accessible to the authenticated user.",
        parameters=REPORT_LIST_FILTER_PARAMETERS,
    ),
    create=extend_schema(
        description=(
            "Schedule generation of a stored report. The reports.view permission "
            "authorizes the complete selected scope."
        ),
        request=ReportCreateSerializer,
        responses={HTTP_202_ACCEPTED: REPORT_TASK_RESPONSE_SERIALIZER},
    ),
    retrieve=extend_schema(
        description="Return report metadata, stored data, and rendered format links."
    ),
)
class ReportViewSet(viewsets.ModelViewSet):
    queryset = Report.objects.none()
    serializer_class = ReportSerializer
    http_method_names = ("get", "post", "head", "options")
    permission_classes = (IsAuthenticated,)
    request: AuthenticatedRequest  # type: ignore[assignment]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Report.objects.none()
        queryset = Report.objects.select_related(
            "creator", "workspace", "project", "category", "component"
        ).filter_access(self.request.user)
        if self.action == "list":
            queryset = queryset.metadata()
            query_serializer = ReportListQuerySerializer(
                data=cast("Request", self.request).query_params,
                context={"request": self.request},
            )
            query_serializer.is_valid(raise_exception=True)
            query_filters = query_serializer.validated_data
            if kind := query_filters.get("kind"):
                queryset = queryset.filter(kind=kind)
            if workspace := query_filters.get("workspace"):
                queryset = queryset.filter(workspace_id=workspace)
            if project := query_filters.get("project"):
                queryset = queryset.filter(project__slug=project)
            if category := query_filters.get("category"):
                queryset = queryset.filter(category_id=category)
            if component := query_filters.get("component"):
                queryset = queryset.filter(component=component)
        return queryset

    def get_serializer_class(self):
        if self.action == "create":
            return ReportCreateSerializer
        if self.action == "list":
            return ReportListSerializer
        return ReportSerializer

    def create(self, request: Request, *args, **kwargs):
        serializer = ReportCreateSerializer(
            data=request.data, context={"request": request}
        )
        return enqueue_report(request, serializer)

    def get_rendered_report(self, style: str):
        report = self.get_object()
        response = render_report_data(report, style)
        extension = "json" if style == "json" else style
        response["Content-Disposition"] = content_disposition_header(
            as_attachment=True, filename=f"report-{report.pk}.{extension}"
        )
        return response

    @extend_schema(
        description="Download stored report data without report metadata.",
        responses={(HTTP_200_OK, "application/json"): REPORT_JSON_RESPONSE},
    )
    @action(detail=True, methods=["get"])
    def json(self, request: Request, **kwargs):
        return self.get_rendered_report("json")

    @extend_schema(
        description="Download the report rendered as HTML.",
        responses={(HTTP_200_OK, "text/html"): REPORT_HTML_RESPONSE},
    )
    @action(detail=True, methods=["get"])
    def html(self, request: Request, **kwargs):
        return self.get_rendered_report("html")

    @extend_schema(
        description="Download the report rendered as reStructuredText.",
        responses={(HTTP_200_OK, "text/plain"): REPORT_RST_RESPONSE},
    )
    @action(detail=True, methods=["get"])
    def rst(self, request: Request, **kwargs):
        return self.get_rendered_report("rst")


class TasksViewSet(ViewSet):
    # Task-related data is handled and queried to Celery.
    # There is no Django model associated with tasks.
    permission_classes = (IsAuthenticated,)
    serializer_class = TaskSerializer

    def get_task(
        self, request, pk, permission: str | None = None
    ) -> tuple[AsyncResult, Component | None, dict]:
        obj: Model
        component: Component | None
        permission_components: list[Component] | None = None
        user = cast("User", request.user)
        task: AsyncResult = AsyncResult(str(pk))
        metadata = get_task_metadata(str(pk)) or {}
        if translation_id := metadata.get("translation_id"):
            translation = get_object_or_404(
                Translation.objects.filter_access(user), pk=translation_id
            )
            obj = translation
            component = translation.component
        elif component_ids := metadata.get("component_ids"):
            unique_component_ids = set(component_ids)
            existing_component_ids = set(
                Component.objects.filter(pk__in=unique_component_ids).values_list(
                    "pk", flat=True
                )
            )
            component_queryset = Component.objects.filter_access(user).filter(
                pk__in=existing_component_ids
            )
            if permission:
                permission_components = list(
                    component_queryset.select_related("project").order_by("pk")
                )
                accessible_component_ids = {
                    candidate.pk for candidate in permission_components
                }
            else:
                # Polling needs visibility for the entire scope, but only one
                # component instance to represent the task.
                accessible_component_ids = set(
                    component_queryset.values_list("pk", flat=True)
                )
            if accessible_component_ids != existing_component_ids or (
                existing_component_ids != unique_component_ids
                and metadata.get("user_id") != user.pk
            ):
                msg = "Invalid task"
                raise Http404(msg)
            if accessible_component_ids:
                component = (
                    permission_components[0]
                    if permission_components is not None
                    else get_object_or_404(
                        component_queryset.select_related("project"),
                        pk=min(accessible_component_ids),
                    )
                )
                obj = component
            else:
                component = None
                obj = user
        elif component_id := metadata.get("component_id"):
            component = get_object_or_404(
                Component.objects.filter_access(user), pk=component_id
            )
            obj = component
        elif (user_id := metadata.get("user_id")) is not None:
            if user_id != user.id:
                msg = "Invalid task"
                raise Http404(msg)
            obj = user
            component = None
        else:
            msg = "Invalid task"
            raise Http404(msg)

        # Check access or permission
        if permission:
            if component is None:
                raise PermissionDenied
            if permission_components is not None:
                if not all(
                    user.has_perm(permission, candidate)
                    for candidate in permission_components
                ):
                    raise PermissionDenied
            elif not user.has_perm(permission, obj):
                raise PermissionDenied
        elif component is not None and not user.can_access_component(component):
            raise PermissionDenied

        return task, component, metadata

    @extend_schema(
        summary="Get a background task",
        description=(
            "Poll the task URL with the same credentials until `completed` is true, "
            "then inspect the operation-specific `result`. Deletion can return null, "
            "repository operations return an outcome flag, uploads return import "
            "counts or an error, and automatic translation can report partial failures.\n\n"
            "Task access requires visibility over its authorized scope. Log entries "
            "are restricted to accessible components. Sensitive repository "
            "diagnostics additionally require permission to view the upstream "
            "repository location. Automatic translation warnings hide source "
            "component details when the caller cannot access them."
        ),
        methods=["get"],
        responses=TaskSerializer,
    )
    def retrieve(self, request: Request, pk=None):
        task, component, metadata = self.get_task(request, pk)
        result = sanitize_task_result(
            task.id, task.result, cast("User", request.user), metadata=metadata
        )
        if task.ready() and isinstance(result, dict):
            store_task_completion_message(request, task, result=result)
        serializer = self.serializer_class(
            {
                "completed": task.ready(),
                "progress": get_task_progress(task),
                "result": str(result) if isinstance(result, Exception) else result,
                "log": "\n".join(
                    get_visible_task_log(task.id, cast("User", request.user))
                ),
                "cancellable": metadata.get("cancellable", component is not None),
            }
        )
        return Response(serializer.data)

    @extend_schema(
        summary="Cancel a background task",
        description=(
            "Requires permission to edit each component associated with the task. "
            "Inspect `cancellable` before requesting cancellation. Repository "
            "operations cannot be cancelled because interruption could leave the "
            "repository in an incomplete state."
        ),
        methods=["delete"],
        responses={
            HTTP_204_NO_CONTENT: None,
            HTTP_403_FORBIDDEN: OpenApiResponse(
                response=ErrorResponse403Serializer,
                description="The authenticated user does not have permission for this operation.",
            ),
            HTTP_409_CONFLICT: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                    "required": ["detail"],
                },
                description="This task cannot be cancelled.",
            ),
        },
    )
    def destroy(self, request: Request, pk=None):
        task, component, metadata = self.get_task(request, pk, "component.edit")
        if not metadata.get("cancellable", True):
            return Response(
                {"detail": "This task cannot be cancelled."},
                status=HTTP_409_CONFLICT,
            )
        if not task.ready() and component is not None:
            task.revoke(terminate=True)
            # Unlink task from component
            if component.background_task_id == pk:
                component.delete_background_task()
        return Response(status=HTTP_204_NO_CONTENT)


@extend_schema_view(
    list=extend_schema(description="Return a list of add-ons."),
    retrieve=extend_schema(description="Returns information about add-on information."),
    partial_update=extend_schema(description="Edit partial information about add-on."),
)
class AddonViewSet(
    SensitiveSessionVerificationMixin,
    viewsets.ReadOnlyModelViewSet,
    UpdateModelMixin,
    DestroyModelMixin,
):
    queryset = Addon.objects.none()
    serializer_class = AddonSerializer
    request: AuthenticatedRequest  # type: ignore[assignment]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        add_never_cache_headers(response)
        return response

    @extend_schema(
        description="Preview an automation without executing operations. Requires add-on management permission.",
        request=AutomationPreviewRequestSerializer,
        responses={
            200: inline_serializer(
                "AutomationPreviewResponse",
                {
                    "workflow": serializers.JSONField(),
                    "context": serializers.JSONField(),
                    "trace": serializers.ListField(child=serializers.JSONField()),
                    "preview": serializers.BooleanField(),
                },
            )
        },
    )
    @action(detail=True, methods=["post"])
    def preview(self, request: Request, **kwargs):
        instance = self.get_object()
        self.perm_check(request, instance)
        if not instance.is_valid or not getattr(instance.addon, "has_preview", False):
            raise ValidationError({"detail": "This add-on does not support preview."})
        fields = AutomationPreviewRequestSerializer(data=request.data)
        fields.fields["component"].required = instance.addon.preview_component_required
        fields.fields["workflow"].required = instance.addon.preview_workflow_required
        fields.is_valid(raise_exception=True)
        try:
            result = instance.addon.preview(
                fields.validated_data.get(
                    "workflow", instance.configuration.get("workflow")
                ),
                fields.validated_data.get("component"),
                fields.validated_data.get("change"),
                actor=request.user,
            )
        except DjangoValidationError as error:
            raise ValidationError(
                error.message_dict
                if hasattr(error, "error_dict")
                else {"workflow": error.messages}
            ) from error
        return Response(result)

    def get_queryset(self):
        return Addon.objects.filter_access(self.request.user).order_by("id")

    def retrieve(self, request: Request, *args, **kwargs):
        instance = self.get_object()
        if instance.is_valid and instance.addon.verify_configuration:
            self.check_sensitive_verification(request)
        return Response(self.get_serializer(instance).data)

    def perm_check(self, request: Request, instance: Addon) -> None:
        if instance.component:
            # Component-level add-ons
            if not request.user.has_perm("component.edit", instance.component):
                self.permission_denied(request, "Can not manage addons")
        elif instance.category:
            # Category-level add-ons
            if not request.user.has_perm("project.edit", instance.category.project):
                self.permission_denied(request, "Can not manage addons")
        elif instance.project:
            # Project-level add-ons
            if not request.user.has_perm("project.edit", instance.project):
                self.permission_denied(request, "Can not manage addons")
        elif not request.user.has_perm("management.addons"):
            # Site-wide add-ons
            self.permission_denied(request, "Can not manage addons")

    def update(self, request: Request, *args, **kwargs):
        """Edit full information about add-on."""
        instance = self.get_object()
        self.perm_check(request, instance)
        return super().update(request, *args, **kwargs)

    def destroy(self, request: Request, *args, **kwargs):
        """Delete add-on."""
        instance = self.get_object()
        self.perm_check(request, instance)
        if instance.is_valid and instance.addon.verify_configuration:
            self.check_sensitive_verification(request)
        return super().destroy(request, *args, **kwargs)

    @extend_schema(
        description="Trigger manual execution of an add-on. Automations accept component and change context and run their saved workflow.",
        methods=["post"],
        request=AutomationExecutionRequestSerializer,
        responses={
            HTTP_202_ACCEPTED: inline_serializer(
                "AddonTriggerResponse",
                {
                    "detail": serializers.CharField(),
                    "url": serializers.URLField(),
                    "logs_url": serializers.URLField(),
                },
            )
        },
    )
    @action(detail=True, methods=["post"])
    def trigger(self, request: Request, **kwargs):
        instance = self.get_object()
        self.perm_check(request, instance)

        if not instance.can_run_manually:
            raise ValidationError(
                {"detail": gettext("This add-on cannot be triggered manually.")}
            )

        fields = AutomationExecutionRequestSerializer(
            data=request.data if instance.addon.execution_form is not None else {}
        )
        fields.is_valid(raise_exception=True)
        try:
            instance.schedule_manual_run(
                user_id=request.user.pk,
                component_id=fields.validated_data.get("component"),
                change_id=fields.validated_data.get("change"),
            )
        except DjangoValidationError as error:
            raise ValidationError(
                error.message_dict
                if hasattr(error, "error_dict")
                else {"workflow": error.messages}
            ) from error

        return Response(
            {
                "detail": gettext("Add-on run has been scheduled."),
                "url": reverse(
                    "api:addon-detail", kwargs={"pk": instance.pk}, request=request
                ),
                "logs_url": reverse(
                    "addon-logs", kwargs={"pk": instance.pk}, request=request
                ),
            },
            status=HTTP_202_ACCEPTED,
        )
