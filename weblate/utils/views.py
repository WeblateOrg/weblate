# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Helper methods for views."""

from __future__ import annotations

import os
import stat
import tempfile
import time
from contextlib import contextmanager, suppress
from enum import Enum, auto
from functools import wraps
from pathlib import Path
from shutil import copyfileobj

# pylint: disable-next=unused-import
from typing import TYPE_CHECKING, cast
from uuid import UUID
from zipfile import ZipFile

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.paginator import EmptyPage, Paginator
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseRedirect,
    StreamingHttpResponse,
)
from django.shortcuts import aget_object_or_404, get_object_or_404
from django.utils.cache import get_conditional_response
from django.utils.http import content_disposition_header, http_date
from django.utils.translation import activate, gettext, gettext_lazy, pgettext_lazy
from django.views.decorators.gzip import gzip_page
from django.views.generic.base import View
from django.views.generic.edit import FormView

from weblate.formats.base import is_identity_safe_exporter
from weblate.formats.models import EXPORTERS, FILE_FORMATS
from weblate.lang.models import Language
from weblate.trans.models import Category, Component, Project, Translation, Unit
from weblate.utils import messages
from weblate.utils.errors import report_error
from weblate.utils.files import (
    is_managed_vcs_metadata_path,
    is_unsafe_path,
    resolve_path,
)
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.responses import IncrementalFileResponse
from weblate.utils.stats import (
    CategoryLanguage,
    ProjectLanguage,
    WorkspaceLanguage,
    prefetch_stats,
)
from weblate.vcs.git import LocalRepository
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from django.db.models import Model, QuerySet
    from django.http import HttpRequest, HttpResponseBase, QueryDict

    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.trans.mixins import BaseURLMixin
    from weblate.utils.stats import BaseStats


class UnsupportedPathObjectError(Http404):
    pass


class ComponentSlugMismatch(Http404):
    def __init__(
        self, component: Component, project: Project, component_index: int
    ) -> None:
        super().__init__()
        self.component = component
        self.project = project
        self.component_index = component_index


def key_name(instance):
    if isinstance(instance, Workspace):
        return instance.display_name
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.formatting import get_breadcrumbs

    return "/".join(
        str(item) for item in get_breadcrumbs(instance, flags=False, only_names=True)
    )


def key_translated(instance):
    return instance.stats.translated_percent


def key_approved(instance):
    stats = instance.stats
    # Mixed listings can include objects without review workflow enabled.
    if stats.has_review:
        return stats.approved_percent + stats.readonly_percent
    return 0


def key_unreviewed(instance):
    stats = instance.stats
    # Mixed listings can include objects without review workflow enabled.
    if stats.has_review:
        return stats.waiting_review
    return 0


def key_total(instance):
    return instance.stats.all


def key_untranslated(instance):
    return instance.stats.todo


def key_untranslated_words(instance):
    return instance.stats.todo_words


def key_untranslated_chars(instance):
    return instance.stats.todo_chars


def key_nottranslated(instance):
    return instance.stats.nottranslated


def key_checks(instance):
    return instance.stats.allchecks


def key_suggestions(instance):
    return instance.stats.suggestions


def key_comments(instance):
    return instance.stats.comments


SORT_KEYS = {
    "name": key_name,
    "approved": key_approved,
    "translated": key_translated,
    "unreviewed": key_unreviewed,
    "total": key_total,
    "untranslated": key_untranslated,
    "untranslated_words": key_untranslated_words,
    "untranslated_chars": key_untranslated_chars,
    "nottranslated": key_nottranslated,
    "checks": key_checks,
    "suggestions": key_suggestions,
    "comments": key_comments,
}


def optional_form(form, perm_user, perm, perm_obj, **kwargs):
    if not perm_user.has_perm(perm, perm_obj):
        return None
    return form(**kwargs)


def get_percent_color(percent) -> str:
    if percent >= 85:
        return "#158068"
    if percent >= 50:
        return "#1565c0"
    return "#cc3d20"


def get_page_limit(request: HttpRequest, default: int) -> tuple[int, int]:
    """Return page and limit as integers."""
    try:
        limit = int(request.GET.get("limit", default))
    except ValueError:
        limit = default
    # Cap it to range 10 - 2000
    limit = min(max(10, limit), 2000)
    try:
        page = int(request.GET.get("page", 1))
    except ValueError:
        page = 1
    page = max(1, page)
    return page, limit


def sort_objects(object_list, sort_by: str):
    if sort_by.startswith("-"):
        sort_key = sort_by[1:]
        reverse = True
    else:
        sort_key = sort_by
        reverse = False
    try:
        key = SORT_KEYS[sort_key]
    except KeyError:
        return object_list, None
    return sorted(object_list, key=key, reverse=reverse), sort_by


def get_paginator(
    request: AuthenticatedHttpRequest,
    object_list,
    *,
    page_limit: int | None = None,
    max_page_limit: int | None = None,
    stats: bool = False,
    sort_by: str | None = None,
):
    """Return paginator and current page."""
    page, limit = get_page_limit(request, page_limit or settings.DEFAULT_PAGE_LIMIT)
    if max_page_limit is not None:
        limit = min(limit, max_page_limit)
    stats_fetched = False
    if sort_by:
        # All but ordering by name needs stats
        if sort_by != "name" and stats:
            object_list = prefetch_stats(object_list)
            stats_fetched = True

        object_list, sort_by = sort_objects(object_list, sort_by)
    paginator = Paginator(object_list, limit)
    paginator.sort_by = sort_by  # type: ignore[attr-defined]
    try:
        result = paginator.page(page)
    except EmptyPage:
        result = paginator.page(paginator.num_pages)

    # Prefetch stats if asked for and were not yet fetched
    if stats and not stats_fetched:
        return prefetch_stats(result)

    return result


class PathViewMixin(View):
    supported_path_types: tuple[type[Model | BaseURLMixin] | None, ...] = ()
    request: AuthenticatedHttpRequest

    def get_path_object(self):
        if not self.supported_path_types:
            msg = "Specifying supported path types is required"
            raise ValueError(msg)
        return parse_path(
            self.request, self.kwargs.get("path", ""), self.supported_path_types
        )

    def setup(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:  # type: ignore[override]
        super().setup(request, *args, **kwargs)
        self.path_object = self.get_path_object()


SORT_CHOICES = {
    "-priority,position": gettext_lazy("Position and priority"),
    "position": gettext_lazy("Position"),
    "priority": gettext_lazy("Priority"),
    "labels": gettext_lazy("Labels"),
    "source": gettext_lazy("Source string"),
    "target": gettext_lazy("Target string"),
    "timestamp": gettext_lazy("String age"),
    "last_updated": gettext_lazy("Last updated"),
    "num_words": gettext_lazy("Number of words"),
    "num_comments": gettext_lazy("Number of comments"),
    "num_failing_checks": gettext_lazy("Number of failing checks"),
    "context": pgettext_lazy("Translation key", "Key"),
    "location": gettext_lazy("String location"),
    "component,-priority": gettext_lazy("Component and priority"),
}

SORT_LOOKUP = {key.replace("-", ""): value for key, value in SORT_CHOICES.items()}


def get_sort_name(
    request: AuthenticatedHttpRequest, obj=None, query_data: QueryDict | None = None
):
    """Get sort name."""
    if isinstance(
        obj,
        (
            Project,
            Category,
            ProjectLanguage,
            CategoryLanguage,
            Workspace,
            WorkspaceLanguage,
        ),
    ):
        default = "component,-priority"
    elif hasattr(obj, "component") and obj.component.is_glossary:
        default = "source"
    else:
        default = "-priority,position"
    data = request.GET if query_data is None else query_data
    sort_query = data.get("sort_by", default)
    sort_params = sort_query.replace("-", "")
    sort_name = SORT_LOOKUP.get(sort_params, gettext("Position and priority"))
    return {
        "query": sort_query,
        "name": sort_name,
    }


# ruff: ignore[complex-structure]
def parse_path(
    request: AuthenticatedHttpRequest | None,
    path: list[str] | tuple[str, ...] | None,
    types: tuple[type[Model | BaseURLMixin] | None, ...],
):
    if None in types and not path:
        return None

    allowed_types = {x for x in types if x is not None}

    def check_type(cls) -> None:
        if cls not in allowed_types:
            msg = f"Not supported object type: {cls}"
            raise UnsupportedPathObjectError(msg)

    if path is None:
        msg = "Missing path"
        raise UnsupportedPathObjectError(msg)

    path = list(path)

    # Workspace URL
    if path[:2] == ["-", "workspace"]:
        language_scope = len(path) == 5 and path[3] == "-"
        check_type(WorkspaceLanguage if language_scope else Workspace)
        if len(path) != 3 and not language_scope:
            msg = "Invalid workspace path"
            raise UnsupportedPathObjectError(msg)
        try:
            workspace_id = UUID(path[2])
        except ValueError as error:
            msg = "Invalid workspace id"
            raise Http404(msg) from error
        workspace = get_object_or_404(
            Workspace.objects.with_display_names(), pk=workspace_id
        )
        if request is not None and not workspace.can_view(request.user):
            msg = "Access denied"
            raise Http404(msg)
        if language_scope:
            language = get_object_or_404(Language, code=path[4])
            return WorkspaceLanguage(workspace, language)
        return workspace

    # Language URL
    if path[:2] == ["-", "-"] and len(path) == 3:
        if path[2] == "-" and None in types:
            return None
        check_type(Language)
        return get_object_or_404(Language, code=path[2])

    # First level is always project
    project = get_object_or_404(
        Project.objects.select_related("workspace"), slug=path.pop(0)
    )
    if request is not None:
        request.user.check_access(project)
    if not path:
        check_type(Project)
        return project

    # Project/language special case
    if path[0] == "-" and len(path) == 2:
        check_type(ProjectLanguage)
        language = get_object_or_404(Language, code=path[1])
        return ProjectLanguage(project, language)

    if not allowed_types & {Component, Category, Translation, Unit}:
        msg = "No remaining supported object type"
        raise UnsupportedPathObjectError(msg)

    # Component/category structure
    current: Project | Category | Component = project
    category_args: dict[str, Project | None] = {"category": None}
    component_index = 1
    while path:
        slug = path.pop(0)

        # Category/language special case
        if slug == "-" and len(path) == 1:
            language = get_object_or_404(Language, code=path[0])
            check_type(CategoryLanguage)
            if not isinstance(current, Category):
                raise TypeError
            return CategoryLanguage(current, language)

        try:
            component = current.component_set.get(slug__iexact=slug, **category_args)
        except (Component.DoesNotExist, Component.MultipleObjectsReturned):
            component = None
        if component is not None and component.slug == slug:
            current = component
            if request is not None:
                request.user.check_access_component(current)
            break

        # An exact category wins over a differently cased component.
        with suppress(Category.DoesNotExist):
            current = cast("Project | Category", current).category_set.get(
                slug=slug, **category_args
            )
            category_args = {"project": project}
            component_index += 1
            continue

        if component is not None and request is not None:
            request.user.check_access_component(component)
            raise ComponentSlugMismatch(component, project, component_index)

        # Nothing more to try
        msg = f"Object {slug} not found in {current}"
        raise Http404(msg)

    # Nothing left, return current object
    if not path:
        if not isinstance(current, tuple(allowed_types)):
            msg = f"Not supported object type: {current.__class__}"
            raise UnsupportedPathObjectError(msg)
        return current

    if not allowed_types & {Translation, Unit}:
        msg = "No remaining supported object type"
        raise UnsupportedPathObjectError(msg)

    translation = get_object_or_404(
        cast("Component", current).translation_set.select_related("language", "plural"),
        language__code=path.pop(0),
    )
    if not path:
        check_type(Translation)
        return translation

    if len(path) > 1:
        msg = f"Invalid path left: {'/'.join(path)}"
        raise UnsupportedPathObjectError(msg)

    unitid = path.pop(0)

    if not unitid.isdigit():
        msg = f"Invalid unit id: {unitid}"
        raise Http404(msg)

    check_type(Unit)
    return get_object_or_404(translation.unit_set, pk=int(unitid))


def parse_path_for_public_sharing(
    request: AuthenticatedHttpRequest,
    path: list[str] | tuple[str, ...] | None,
    types: tuple[type[Model | BaseURLMixin] | None, ...],
):
    """Parse a path using ACL unless its project permits public sharing."""
    if path and tuple(path[:2]) == ("-", "workspace"):
        return parse_path(request, path, types)
    if path and path[0] != "-":
        is_publicly_shared = (
            Project.objects.publicly_shared().filter(slug=path[0]).exists()
        )
        if not is_publicly_shared:
            return parse_path(request, path, types)
    return parse_path(None, path, types)


async def _workspace_can_view(
    request: AuthenticatedHttpRequest, workspace: Workspace
) -> bool:
    user = request.user
    if await user.allowed_projects.filter(workspace=workspace).aexists():
        return True
    if any(
        user.has_perm(permission, workspace)
        for permission in (
            "workspace.edit",
            "workspace.add_project",
            "workspace.edit_members",
        )
    ):
        return True
    if user.has_perm("management.use"):
        return True
    if "weblate.billing" in settings.INSTALLED_APPS:
        with suppress(AttributeError, ObjectDoesNotExist):
            return bool(user.has_perm("meta:billing.view", workspace.billing))
    return False


# ruff: ignore[complex-structure]
async def aparse_path(
    request: AuthenticatedHttpRequest | None,
    path: list[str] | tuple[str, ...] | None,
    types: tuple[type[Model | BaseURLMixin] | None, ...],
):
    if None in types and not path:
        return None

    allowed_types = {x for x in types if x is not None}
    if request is not None:
        await request.user.aprepare_permissions()

    def check_type(cls) -> None:
        if cls not in allowed_types:
            msg = f"Not supported object type: {cls}"
            raise UnsupportedPathObjectError(msg)

    if path is None:
        msg = "Missing path"
        raise UnsupportedPathObjectError(msg)

    path = list(path)

    # Workspace URL
    if path[:2] == ["-", "workspace"]:
        language_scope = len(path) == 5 and path[3] == "-"
        check_type(WorkspaceLanguage if language_scope else Workspace)
        if len(path) != 3 and not language_scope:
            msg = "Invalid workspace path"
            raise UnsupportedPathObjectError(msg)
        try:
            workspace_id = UUID(path[2])
        except ValueError as error:
            msg = "Invalid workspace id"
            raise Http404(msg) from error
        workspaces = (
            Workspace.objects.select_related("billing")
            if "weblate.billing" in settings.INSTALLED_APPS
            else Workspace.objects.all()
        )
        workspace = await aget_object_or_404(
            workspaces.with_display_names(), pk=workspace_id
        )
        if request is not None and not await _workspace_can_view(request, workspace):
            msg = "Access denied"
            raise Http404(msg)
        if language_scope:
            language = await aget_object_or_404(Language, code=path[4])
            return WorkspaceLanguage(workspace, language)
        return workspace

    # Language URL
    if path[:2] == ["-", "-"] and len(path) == 3:
        if path[2] == "-" and None in types:
            return None
        check_type(Language)
        return await aget_object_or_404(Language, code=path[2])

    # First level is always project
    project = await aget_object_or_404(
        Project.objects.select_related("workspace"), slug=path.pop(0)
    )
    if request is not None:
        request.user.check_access(project)
    if not path:
        check_type(Project)
        return project

    # Project/language special case
    if path[0] == "-" and len(path) == 2:
        check_type(ProjectLanguage)
        language = await aget_object_or_404(Language, code=path[1])
        return ProjectLanguage(project, language)

    if not allowed_types & {Component, Category, Translation, Unit}:
        msg = "No remaining supported object type"
        raise UnsupportedPathObjectError(msg)

    # Component/category structure
    current: Project | Category | Component = project
    category_args = {"category": None}
    while path:
        slug = path.pop(0)

        # Category/language special case
        if slug == "-" and len(path) == 1:
            language = await aget_object_or_404(Language, code=path[0])
            check_type(CategoryLanguage)
            if not isinstance(current, Category):
                raise TypeError
            return CategoryLanguage(current, language)

        # Try component first
        with suppress(Component.DoesNotExist):
            current = await current.component_set.select_related("project").aget(
                slug=slug, **category_args
            )
            if request is not None:
                request.user.check_access_component(current)
            break

        # Try category
        with suppress(Category.DoesNotExist):
            current = (
                await cast("Project | Category", current)
                .category_set.select_related("project", "category")
                .aget(slug=slug, **category_args)
            )
            category_args = {}
            continue

        # Nothing more to try
        msg = f"Object {slug} not found in {current}"
        raise Http404(msg)

    # Nothing left, return current object
    if not path:
        if not isinstance(current, tuple(allowed_types)):
            msg = f"Not supported object type: {current.__class__}"
            raise UnsupportedPathObjectError(msg)
        return current

    if not allowed_types & {Translation, Unit}:
        msg = "No remaining supported object type"
        raise UnsupportedPathObjectError(msg)

    translation = await aget_object_or_404(
        cast("Component", current).translation_set.select_related("language", "plural"),
        language__code=path.pop(0),
    )
    if not path:
        check_type(Translation)
        return translation

    if len(path) > 1:
        msg = f"Invalid path left: {'/'.join(path)}"
        raise UnsupportedPathObjectError(msg)

    unitid = path.pop(0)

    if not unitid.isdigit():
        msg = f"Invalid unit id: {unitid}"
        raise Http404(msg)

    check_type(Unit)
    return await aget_object_or_404(translation.unit_set, pk=int(unitid))


class UnitScope(Enum):
    """Components covered by project and category unit lookups."""

    #: Own components and components shared into the project, as in statistics.
    EFFECTIVE = auto()
    #: Only the components the project owns.
    OWNED = auto()


def _project_units_filter(project: Project, scope: UnitScope) -> dict[str, object]:
    """Return the unit filter for a project in the given scope."""
    if scope is UnitScope.EFFECTIVE and project.has_shared_components:
        return {"translation__component__in": project.child_components}
    return {"translation__component__project": project}


def _category_component_ids(
    category: Category, scope: UnitScope
) -> QuerySet | set[int]:
    """Return the component IDs of a category tree in the given scope."""
    if scope is UnitScope.EFFECTIVE:
        return category.get_component_ids_with_links()
    return category.all_component_ids


def parse_path_units(
    request: AuthenticatedHttpRequest,
    path: list[str] | tuple[str, ...],
    types: tuple[type[Model | BaseURLMixin] | None, ...],
    *,
    scope: UnitScope,
):
    """
    Parse a path and return the object, its units and the template context.

    Callers choose the scope explicitly for project and category paths: views
    showing strings to translators use the effective scope, operations changing
    data use the owned scope.
    """
    obj = parse_path(request, path, types)

    access_units = Unit.objects.filter_access(request.user)

    context = {"components": None, "path_object": obj}
    if isinstance(obj, Translation):
        # Not using access_units because parse_path performed the permission check
        unit_set = obj.unit_set.all()
        context["translation"] = obj
        context["component"] = obj.component
        context["project"] = obj.component.project
        context["components"] = [obj.component]
    elif isinstance(obj, Component):
        # Not using access_units because parse_path performed the permission check
        unit_set = Unit.objects.filter(translation__component=obj).prefetch()
        context["component"] = obj
        context["project"] = obj.project
        context["components"] = [obj]
    elif isinstance(obj, Project):
        unit_set = access_units.filter(**_project_units_filter(obj, scope)).prefetch()
        context["project"] = obj
    elif isinstance(obj, WorkspaceLanguage):
        unit_set = access_units.filter(
            translation__component__project__workspace=obj.workspace,
            translation__language=obj.language,
        ).prefetch()
        context["workspace"] = obj.workspace
        context["language"] = obj.language
    elif isinstance(obj, Workspace):
        unit_set = access_units.filter(
            translation__component__project__workspace=obj
        ).prefetch()
        context["workspace"] = obj
    elif isinstance(obj, ProjectLanguage):
        unit_set = access_units.filter(
            translation__language=obj.language,
            **_project_units_filter(obj.project, scope),
        ).prefetch()
        context["project"] = obj.project
        context["language"] = obj.language
    elif isinstance(obj, Category):
        unit_set = access_units.filter(
            translation__component_id__in=_category_component_ids(obj, scope)
        ).prefetch()
        context["project"] = obj.project
    elif isinstance(obj, CategoryLanguage):
        unit_set = access_units.filter(
            translation__component_id__in=_category_component_ids(obj.category, scope),
            translation__language=obj.language,
        ).prefetch()
        context["project"] = obj.category.project
        context["language"] = obj.language
    elif isinstance(obj, Language):
        unit_set = access_units.filter(translation__language=obj).prefetch()
        context["language"] = obj
    elif obj is None:
        unit_set = access_units.prefetch()
    else:
        msg = f"Unsupported result: {obj}"
        raise TypeError(msg)

    return obj, unit_set, context


def guess_filemask_from_doc(data, docfile=None) -> None:
    if "filemask" in data:
        return

    if docfile is None:
        docfile = data["docfile"]

    ext = ""
    if hasattr(docfile, "name"):
        ext = os.path.splitext(os.path.basename(docfile.name))[1]

    if not ext and "file_format" in data and data["file_format"] in FILE_FORMATS:
        ext = FILE_FORMATS[data["file_format"]].extension()

    data["filemask"] = f"{data.get('slug', 'translations')}/*{ext}"


def create_component_from_doc(data, docfile, target_language: Language | None = None):
    # Calculate filename
    uploaded = docfile or data["docfile"]
    guess_filemask_from_doc(data, uploaded)
    filemask = data["filemask"]
    file_language_code = (
        target_language.code
        if target_language  # bilingual file
        else data["source_language"].code
        if "source_language" in data
        else settings.DEFAULT_LANGUAGE
    )
    filename = filemask.replace("*", file_language_code)
    # Create fake component (needed to calculate path)
    fake = Component(
        project=data["project"],
        slug=data["slug"],
        name=data["name"],
        category=data.get("category", None),
        filemask=filemask,
    )

    if not target_language:
        fake.template = filename

    # Create repository
    LocalRepository.from_files(fake.full_path, {filename: uploaded.read()})
    return fake


def create_component_from_zip(data, zipfile=None):
    # Create fake component (needed to calculate path)
    fake = Component(
        project=data["project"],
        category=data.get("category", None),
        slug=data["slug"],
        name=data["name"],
    )

    # Create repository
    LocalRepository.from_zip(fake.full_path, zipfile or data["zipfile"])
    return fake


def try_set_language(lang) -> None:
    """Try to activate language."""
    try:
        activate(lang)
    except Exception:
        # Ignore failure on activating language
        activate("en")


def import_message(
    request: AuthenticatedHttpRequest, count, message_none, message_ok
) -> None:
    if count == 0:
        messages.warning(request, message_none)
    else:
        try:
            message = message_ok % count
        except TypeError:
            message = message_ok
        messages.success(request, message)


def _get_allowed_roots(
    root: str, allowed_roots: list[str] | None
) -> list[tuple[Path, Path]]:
    roots = [root] if allowed_roots is None else allowed_roots
    result = []
    for allowed_root in roots:
        absolute_root = Path(os.path.abspath(allowed_root))
        try:
            resolved_root = absolute_root.resolve(strict=False)
        except OSError:
            continue
        result.append((absolute_root, resolved_root))
    result.sort(key=lambda paths: len(paths[0].parts), reverse=True)
    return result


def _get_containing_root(
    filename: str, allowed_roots: list[tuple[Path, Path]]
) -> tuple[Path, Path] | None:
    absolute_filename = Path(os.path.abspath(filename))
    for absolute_root, resolved_root in allowed_roots:
        if absolute_filename.is_relative_to(absolute_root):
            return absolute_root, resolved_root
    return None


def _is_download_path(
    filename: str, root: str, allowed_roots: list[tuple[Path, Path]]
) -> bool:
    relative_filename = os.path.relpath(filename, root)
    if is_unsafe_path(relative_filename) or is_managed_vcs_metadata_path(
        relative_filename
    ):
        return False

    containing_root = _get_containing_root(filename, allowed_roots)
    if containing_root is None:
        return False
    _absolute_root, resolved_root = containing_root

    try:
        resolved_filename = resolve_path(filename)
    except OSError:
        return False
    resolved_relative_filename = os.path.relpath(resolved_filename, resolved_root)

    return (
        resolved_filename.is_relative_to(resolved_root)
        and not is_unsafe_path(resolved_relative_filename)
        and not is_managed_vcs_metadata_path(resolved_relative_filename)
    )


def _is_download_name(name: str) -> bool:
    return not is_unsafe_path(name) and not is_managed_vcs_metadata_path(name)


def _iter_directory_files(
    directory: str,
    root: str,
    allowed_roots: list[tuple[Path, Path]],
    symlink_budget: list[int],
) -> Generator[str]:
    # os.walk does not descend into directory symlinks. Resolve only a bounded
    # number of file symlinks so ordinary in-root links remain downloadable
    # without repeating deep path resolution for every file in the tree.
    for current_root, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if _is_download_name(name)]
        for name in files:
            if not _is_download_name(name):
                continue
            fullname = os.path.join(current_root, name)
            try:
                is_symlink = stat.S_ISLNK(os.lstat(fullname).st_mode)
            except OSError:
                continue
            if is_symlink:
                if symlink_budget[0] <= 0:
                    continue
                symlink_budget[0] -= 1
                if not _is_download_path(fullname, root, allowed_roots):
                    continue
            yield fullname


def iter_files(
    filenames: list[str],
    root: str,
    allowed_roots: list[str] | None = None,
) -> Generator[str]:
    prepared_allowed_roots = _get_allowed_roots(root, allowed_roots)
    if not prepared_allowed_roots:
        return
    symlink_budget = [32]

    for filename in filenames:
        if not _is_download_path(filename, root, prepared_allowed_roots):
            continue
        if os.path.isdir(filename):
            yield from _iter_directory_files(
                filename, root, prepared_allowed_roots, symlink_budget
            )
        else:
            yield filename


def zip_download(
    root: str,
    filenames: list[str],
    name: str = "translations",
    extra: dict[str, bytes | str] | None = None,
    allowed_roots: list[str] | None = None,
) -> IncrementalFileResponse:
    with zip_download_archive(name) as (response, zipfile):
        write_zip_files(zipfile, root, filenames, allowed_roots)
        if extra:
            for filename, content in extra.items():
                zipfile.writestr(filename, content)

    return response


@contextmanager
def zip_download_archive(
    name: str,
) -> Generator[tuple[IncrementalFileResponse, ZipFile]]:
    """Build a disk-backed ZIP before streaming the completed archive."""
    snapshot = tempfile.TemporaryFile()  # ruff: ignore[open-file-without-context-manager]
    try:
        response = IncrementalFileResponse(
            snapshot,
            content_type="application/zip",
            as_attachment=True,
            filename=f"{name}.zip",
        )
        with ZipFile(snapshot, "w", strict_timestamps=False) as zipfile:
            yield response, zipfile
        # FileResponse initially saw an empty file. Update the completed size.
        response["Content-Length"] = str(snapshot.tell())
        snapshot.seek(0)
    except BaseException:
        snapshot.close()
        raise


def write_zip_files(
    zipfile: ZipFile,
    root: str,
    filenames: list[str],
    allowed_roots: list[str] | None = None,
) -> None:
    """Write validated files into an open ZIP archive."""
    for filename in iter_files(filenames, root, allowed_roots):
        try:
            zipfile.write(filename, arcname=os.path.relpath(filename, root))
        except FileNotFoundError:
            continue


def handle_repository_lock_timeout[**P](
    view: Callable[P, HttpResponseBase],
) -> Callable[P, HttpResponseBase]:
    """Convert repository lock timeouts only at the browser view boundary."""

    @wraps(view)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> HttpResponseBase:
        try:
            return view(*args, **kwargs)
        except WeblateLockTimeoutError as error:
            return repository_lock_timeout_response(error)

    return wrapper


def repository_lock_timeout_response(error: WeblateLockTimeoutError) -> HttpResponse:
    """Return a retryable response when a repository is busy."""
    return HttpResponse(
        gettext("Could not obtain the repository lock for %s to perform the operation.")
        % error.lock.origin,
        content_type="text/plain",
        status=423,
    )


def snapshot_file_response(
    filename: str,
    content_type: str,
    *,
    as_attachment: bool = False,
) -> IncrementalFileResponse:
    """Copy a file into a stable disk-backed download response."""
    snapshot = tempfile.TemporaryFile()  # ruff: ignore[open-file-without-context-manager]
    try:
        with open(filename, "rb") as source:
            copyfileobj(source, snapshot)
        snapshot.seek(0)
        return IncrementalFileResponse(
            snapshot,
            content_type=content_type,
            as_attachment=as_attachment,
            filename=os.path.basename(filename) if as_attachment else "",
        )
    except Exception:
        snapshot.close()
        raise


def _head_file_response(filename: str, content_type: str) -> StreamingHttpResponse:
    """Create file download headers without reading the response body."""
    response = StreamingHttpResponse((), content_type=content_type)
    response["Content-Length"] = os.path.getsize(filename)
    return response


def _download_translation_file_locked(
    translation: Translation, *, head: bool = False
) -> tuple[HttpResponseBase, str]:
    repository = translation.component.effective_repo_component.repository
    if translation.needs_commit():
        # Force flushing pending units
        with repository.lock:
            try:
                translation.commit_pending("download", None)
            except Exception:
                report_error("Download commit", project=translation.component.project)

    with repository.lock.read():
        filenames = translation.filenames
        response: HttpResponseBase

        if len(filenames) == 1:
            filename = filenames[0]
            extension = (
                os.path.splitext(filename)[1]
                or f".{translation.component.file_format_cls.extension()}"
            )
            if not os.path.exists(filename):
                msg = "File not found"
                raise Http404(msg)
            content_type = translation.component.file_format_cls.mimetype()
            if head:
                response = _head_file_response(filename, content_type)
            else:
                # Materialize the response while holding the lock. An open checkout
                # file can still change when rewritten in place.
                response = snapshot_file_response(
                    filename,
                    content_type,
                )
        else:
            extension = ".zip"
            root = translation.get_filename()
            if not root:
                msg = "No file to download"
                raise Http404(msg)
            response = zip_download(
                root,
                filenames,
                translation.full_slug.replace("/", "-"),
            )

    return response, extension


def handle_last_modified(
    request: HttpRequest, stats: BaseStats
) -> HttpResponseBase | None:
    last_modified = stats.last_changed
    if not last_modified:
        return None
    # Respond with 302/412 response if needed
    return get_conditional_response(
        request,
        last_modified=int(last_modified.timestamp()),
    )


@gzip_page
def download_translation_file(
    request,
    translation: Translation,
    fmt: str | None = None,
    query_string: str | None = None,
):
    from weblate.accounts.visibility import can_view_contributor  # ruff: ignore[import-outside-top-level]

    if not is_identity_safe_exporter(
        EXPORTERS.get(fmt or "")
    ) and not can_view_contributor(request.user, translation):
        raise PermissionDenied
    response = handle_last_modified(request, translation.stats)
    if response is not None:
        return response

    if fmt is not None:
        try:
            exporter_cls = EXPORTERS[fmt]
        except KeyError as exc:
            msg = f"Conversion to {fmt} is not supported"
            raise Http404(msg) from exc
        if not exporter_cls.supports(translation):
            msg = "File format is not compatible with this translation"
            raise Http404(msg)
        exporter = exporter_cls(translation=translation)
        units = translation.unit_set.prefetch_full().order_by("position")
        if query_string:
            units = units.search(query_string, user=request.user)
        exporter.add_units(units)
        response = exporter.get_response()
    else:
        response, extension = _download_translation_file_locked(
            translation, head=request.method == "HEAD"
        )

        # Construct filename (do not use real filename as it is usually not
        # that useful)
        project_slug = translation.component.project.slug
        component_slug = translation.component.slug
        language_code = translation.language.code
        filename = f"{project_slug}-{component_slug}-{language_code}{extension}"

        # Fill in response headers
        response["Content-Disposition"] = content_disposition_header(
            as_attachment=True, filename=filename
        )

    # Last-Modified timestamp
    if last_changed := translation.stats.last_changed:
        last_modified = last_changed.timestamp()
    else:
        # Use current timestamp if stats do not have any
        last_modified = time.time()
    response["Last-Modified"] = http_date(int(last_modified))

    return response


def get_form_data[ValueT](
    data: Mapping[str, ValueT | None],
) -> dict[str, ValueT | str]:
    return {key: "" if value is None else value for key, value in data.items()}


def get_form_errors(form):
    yield from form.non_field_errors()
    for field in form:
        for error in field.errors:
            yield gettext("Error in parameter %(field)s: %(error)s") % {
                "field": (
                    field.label
                    if field.name in {"review", "initial_state"}
                    else field.name
                ),
                "error": error,
            }


def show_form_errors(request: AuthenticatedHttpRequest, form) -> None:
    """Show all form errors as a message."""
    for error in get_form_errors(form):
        messages.error(request, error)


class ErrorFormView(FormView):
    request: AuthenticatedHttpRequest

    def form_invalid(self, form):
        """If the form is invalid, redirect to the supplied URL."""
        show_form_errors(self.request, form)
        return HttpResponseRedirect(self.get_success_url())

    def get(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        """There is no GET view here."""
        return HttpResponseRedirect(self.get_success_url())
