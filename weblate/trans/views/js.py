# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import translation
from django.utils.http import urlencode
from django.utils.translation import gettext
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.http import require_GET, require_POST

from weblate.auth.data import PERMISSIONS
from weblate.auth.permissions import (
    REPOSITORY_PERMISSIONS,
    ProjectRepositoryRestriction,
    filter_accessible_repository_restrictions,
    get_project_repository_selection,
    get_repository_permission_components,
)
from weblate.checks.flags import get_flag_choices
from weblate.checks.models import Check
from weblate.checks.parser import FlagLimitError
from weblate.trans.component_creation import (
    get_component_branches,
    get_creation_components,
    get_creation_projects,
)
from weblate.trans.diagnostics import get_diagnostics_context
from weblate.trans.models import (
    Change,
    Component,
    PendingUnitChange,
    Project,
    Translation,
    Unit,
)
from weblate.trans.util import sort_unicode
from weblate.utils.ratelimit import check_rate_limit
from weblate.utils.views import parse_path
from weblate.vcs.base import RepositoryError
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Sequence

    from weblate.auth.models import AuthenticatedHttpRequest

# Upper bound for text rendered by the Markdown preview endpoint.
MARKDOWN_PREVIEW_MAX_LENGTH = 20_000


@never_cache
@require_GET
@login_required
def diagnostics(request: AuthenticatedHttpRequest, path):
    obj = parse_path(request, path, (Project, Workspace))
    if isinstance(obj, Project):
        components = obj.component_set.filter_access(request.user)
        show_projects = False
        libre_cleanup_alerts = obj.libre_cleanup_alerts
    else:
        projects = request.user.allowed_projects.filter(workspace=obj)
        components = Component.objects.filter(project__in=projects).filter_access(
            request.user
        )
        show_projects = True
        billing = obj.billing_or_none if settings.OFFER_HOSTING else None
        libre_cleanup_alerts = billing.libre_cleanup_alerts if billing else ()

    return render(
        request,
        "snippets/diagnostics.html",
        {
            "object": obj,
            "show_projects": show_projects,
            **get_diagnostics_context(
                request.GET, request.user, components, libre_cleanup_alerts
            ),
        },
    )


def get_unit_translations(request: AuthenticatedHttpRequest, unit_id):
    """Return unit's other translations."""
    unit = get_object_or_404(Unit.objects.filter_access(request.user), pk=int(unit_id))
    user = request.user
    user.check_access_component(unit.translation.component)

    return render(
        request,
        "js/translations.html",
        {
            "units": sort_unicode(
                unit.source_unit.unit_set.exclude(pk=unit.pk)
                .prefetch()
                .prefetch_full(),
                user.profile.get_translation_orderer(request),
            ),
            "component": unit.translation.component,
        },
    )


@never_cache
@require_POST
@login_required
def markdown_preview(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render Markdown text for previewing in the editor."""
    text = request.POST.get("text", "")
    if len(text) > MARKDOWN_PREVIEW_MAX_LENGTH:
        return HttpResponseBadRequest(
            gettext("The text is too long to preview."), content_type="text/plain"
        )
    if not check_rate_limit("markdown_preview", request):
        return HttpResponse(
            gettext("Too many preview requests, try again later."),
            content_type="text/plain",
            status=429,
        )
    return render(request, "js/markdown-preview.html", {"text": text})


@require_POST
@login_required
@transaction.atomic
def ignore_check(request: AuthenticatedHttpRequest, check_id):
    obj = get_object_or_404(
        Check.objects.filter_access(request.user).select_for_update(of=("self",)),
        pk=int(check_id),
    )

    if not request.user.has_perm("unit.check", obj):
        raise PermissionDenied

    # Mark check for ignoring
    obj.set_dismiss(state="revert" not in request.GET, user=request.user)
    # response for AJAX
    return JsonResponse({})


@require_POST
@login_required
@transaction.atomic
def ignore_check_source(request: AuthenticatedHttpRequest, check_id):
    obj = get_object_or_404(Check.objects.filter_access(request.user), pk=int(check_id))
    unit = obj.unit.source_unit

    if not request.user.has_perm("unit.check", obj) or not request.user.has_perm(
        "source.edit", unit.translation
    ):
        raise PermissionDenied

    # Mark check for ignoring
    if obj.check_obj is None:
        # Disabled check
        ignore = f"ignore-{obj.name.replace('_', '-')}"
    else:
        ignore = obj.check_obj.ignore_string
    flags = unit.get_unit_flags()
    if ignore not in flags:
        flags.merge(ignore)
        try:
            extra_flags = flags.format_for_storage()
        except FlagLimitError:
            return JsonResponse({"error": FlagLimitError.get_message()}, status=400)
        unit.update_extra_flags(extra_flags, request.user)

    # response for AJAX
    return JsonResponse(
        {
            "extra_flags": unit.extra_flags,
            "all_flags": obj.unit.all_flags.format(),
            "ignore_check": ignore,
        }
    )


@require_POST
@login_required
@transaction.atomic
def dismiss_automatically_translated(request: AuthenticatedHttpRequest, unit_id):
    from weblate.trans.models.source import source_operation  # ruff: ignore[import-outside-top-level]

    unit = get_object_or_404(Unit.objects.filter_access(request.user), pk=int(unit_id))
    with source_operation(unit.translation.component):
        unit = get_object_or_404(
            Unit.objects.filter_access(request.user).select_for_update(), pk=unit.pk
        )
        if not request.user.has_perm("unit.edit", unit):
            raise PermissionDenied

        unit.translate(
            request.user,
            unit.get_target_plurals(),
            unit.state,
            request=request,
        )
    return JsonResponse({})


@login_required
def git_status(request: AuthenticatedHttpRequest, path):
    obj = parse_path(request, path, (Project, Component, Translation))
    if not request.user.has_perm("meta:vcs.maintenance", obj):
        raise PermissionDenied

    component_ids: set[int] | None = None
    repo_components: Sequence[Component] = ()
    push_repo_components: Sequence[Component] = ()
    update_repo_components: Sequence[Component] = ()
    permission_names = dict(PERMISSIONS)
    if isinstance(obj, Project):
        repository_selection = get_project_repository_selection(
            request.user, obj, REPOSITORY_PERMISSIONS
        )
        repo_components = repository_selection.repositories
        operation_selections = {
            permission: get_project_repository_selection(
                request.user, obj, (permission,)
            )
            for permission in REPOSITORY_PERMISSIONS
        }
        repository_operation_restrictions = tuple(
            (
                gettext(permission_names[permission]),
                filter_accessible_repository_restrictions(
                    request.user, selection.restrictions
                ),
            )
            for permission in REPOSITORY_PERMISSIONS
            if (selection := operation_selections[permission]).permission_blockers
        )
        commit_selection = operation_selections["vcs.commit"]
        push_repo_components = operation_selections["vcs.push"].repositories
        update_repo_components = operation_selections["vcs.update"].repositories
        component_ids = {
            component.pk for component in commit_selection.included_components
        }
    else:
        component = obj.component if isinstance(obj, Translation) else obj
        owners = get_repository_permission_components(obj)
        repository_operation_restrictions = tuple(
            (
                gettext(permission_names[permission]),
                filter_accessible_repository_restrictions(
                    request.user,
                    (ProjectRepositoryRestriction((component,), tuple(owners)),),
                ),
            )
            for permission in REPOSITORY_PERMISSIONS
            if not request.user.has_perm(permission, obj)
        )
    repository_restrictions: dict[ProjectRepositoryRestriction, list[str]] = {}
    for permission_name, restrictions in repository_operation_restrictions:
        for restriction in restrictions:
            repository_restrictions.setdefault(restriction, []).append(permission_name)

    if not isinstance(obj, Project):
        if not request.user.has_perm("meta:vcs.status", obj):
            return render(
                request,
                "js/git-repository-restrictions.html",
                {
                    "object": obj,
                    "repository_restrictions": repository_restrictions.items(),
                },
            )
        repo_components = obj.all_repo_components
        push_repo_components = repo_components
        update_repo_components = repo_components
        component_ids = None

    # Filter events from repository
    changes = (
        Change.objects.filter(
            component__in=repo_components, action__in=Change.ACTIONS_REPOSITORY
        )
        .prefetch()
        .recent()
    )

    # Get push label for the first component
    try:
        first_component = push_repo_components[0]
    except IndexError:
        push_label = ""
    else:
        push_label = str(
            first_component.repository_class.get_push_label(first_component)
        )

    pending_units = PendingUnitChange.objects.detailed_count(
        obj, component_ids=component_ids
    )
    is_translation = isinstance(obj, Translation)
    supports_remove_duplicate_units = (
        is_translation and obj.supports_remove_duplicate_units(obj.component)
    )
    supports_cleanup_unused = is_translation and obj.supports_cleanup_unused(
        obj.component
    )
    supports_remove_obsolete_units = (
        is_translation and obj.supports_remove_obsolete_units(obj.component)
    )

    return render(
        request,
        "js/git-status.html",
        {
            "object": obj,
            "changes": changes,
            "changes_url_query": urlencode(
                ("action", action) for action in Change.ACTIONS_REPOSITORY
            ),
            "repositories": repo_components,
            "repository_operation_restrictions": repository_operation_restrictions,
            "repository_restrictions": repository_restrictions.items(),
            "pending_units": pending_units,
            "outgoing_commits": sum(
                repo.count_repo_outgoing for repo in push_repo_components
            ),
            "has_push_branch": any(repo.push_branch for repo in push_repo_components),
            "push_branch_outgoing_commits": sum(
                repo.count_push_branch_outgoing
                for repo in push_repo_components
                if repo.push_branch
            ),
            "missing_commits": sum(
                repo.count_repo_missing for repo in update_repo_components
            ),
            "file_management": is_translation
            and bool(obj.filename)
            and (
                supports_remove_duplicate_units
                or supports_cleanup_unused
                or supports_remove_obsolete_units
            ),
            "supports_remove_duplicate_units": supports_remove_duplicate_units,
            "supports_cleanup_unused": supports_cleanup_unused,
            "supports_remove_obsolete_units": supports_remove_obsolete_units,
            "supports_push": any(
                repo.repository_class.supports_push for repo in push_repo_components
            ),
            "can_push": (
                obj.can_push(repo_components=push_repo_components)
                if isinstance(obj, Project)
                else obj.can_push()
            ),
            "push_label": push_label,
        },
    )


@cache_control(max_age=3600, private=True)
def flag_choices(request: AuthenticatedHttpRequest):
    """Return the catalog of known translation flags as JSON."""
    requested = request.GET.get("lang")
    valid_languages = {code for code, _ in settings.LANGUAGES}

    if requested and requested in valid_languages:
        context = translation.override(requested)
    else:
        context = nullcontext()

    with context:
        choices = list(get_flag_choices())

    return JsonResponse({"choices": choices})


@never_cache
@require_POST
@login_required
def component_branches(request: AuthenticatedHttpRequest) -> JsonResponse:
    """Load branches for a component available in the creation wizard."""
    try:
        component_id = int(request.POST.get("component", ""))
        project = request.POST.get("project")
        project_id = int(project) if project and project != "None" else None
    except ValueError:
        return JsonResponse({"error": "Invalid component or project."}, status=400)
    component = get_object_or_404(
        get_creation_components(
            request.user, get_creation_projects(request.user), project_id
        ).prefetch(alerts=False),
        pk=component_id,
    )
    if not check_rate_limit("component_branches", request):
        return JsonResponse({"error": "Too many branch requests."}, status=429)
    try:
        branches = get_component_branches(component)
    except RepositoryError:
        return JsonResponse(
            {"error": "Could not load repository branches."}, status=502
        )
    return JsonResponse({"branches": branches})
