# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models import Prefetch, Q
from django.utils import timezone
from django.utils.translation import gettext

from weblate.auth.data import (
    SELECTION_ALL,
    SELECTION_ALL_PROTECTED,
    SELECTION_ALL_PUBLIC,
    SELECTION_COMPONENT_LIST,
)
from weblate.checks.flags import Flags
from weblate.formats.base import BilingualUpdateMixin
from weblate.lang.models import Language
from weblate.trans.models import (
    Announcement,
    Category,
    Component,
    ComponentLink,
    ComponentList,
    ContributorAgreement,
    Project,
    Translation,
    Unit,
)
from weblate.utils.state import STATE_APPROVED, STATE_READONLY
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.utils.tracing import start_span
from weblate.workspaces.models import Workspace

from .results import Allowed, ContributorAgreementDenied, Denied

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.db.models import Model, QuerySet

    from weblate.auth.models import Group, User
    from weblate.billing.models import Billing
    from weblate.checks.models import Check
    from weblate.memory.models import Memory
    from weblate.trans.models import Comment, Suggestion
    from weblate.trans.models.translation import TranslationQuerySet

    from .results import PermissionResult

SPECIALS: dict[str, Callable[[User, str, Model], bool | PermissionResult]] = {}
UPLOAD_SCOPE_PERMISSIONS = frozenset({"glossary.upload", "upload.perform"})
UPLOAD_CHECK_BATCH_SIZE = 256
REPOSITORY_PERMISSIONS = ("vcs.push", "vcs.commit", "vcs.reset", "vcs.update")
type PermissionObject = (
    Unit
    | Translation
    | CategoryLanguage
    | Component
    | ProjectLanguage
    | Category
    | Project
    | ComponentList
    | Workspace
)


@dataclass(frozen=True)
class PermissionLanguageScope:
    language_ids: set[int]
    membership_limited: bool


@dataclass(frozen=True)
class ProjectRepositoryScope:
    """Components associated with one repository in a project."""

    repository: Component
    project_components: tuple[Component, ...]
    permission_components: tuple[Component, ...]


@dataclass(frozen=True)
class ProjectRepositoryRestriction:
    """Components omitted because a repository permission is incomplete."""

    project_components: tuple[Component, ...]
    permission_blockers: tuple[Component, ...]


@dataclass(frozen=True)
class ProjectRepositorySelection:
    """Permission-filtered repository scope for a project."""

    repositories: tuple[Component, ...]
    included_components: tuple[Component, ...]
    skipped_components: tuple[Component, ...]
    permission_blockers: tuple[Component, ...]
    restrictions: tuple[ProjectRepositoryRestriction, ...]


def _has_scoped_permission(
    permission: str,
    permissions: set[str],
    langs: PermissionLanguageScope | None,
    language_id: int | None = None,
    *,
    allow_limited_without_language: bool = False,
) -> bool:
    if permission not in permissions:
        return False
    if langs is None:
        return True
    if language_id is None:
        # Team language selections have historically limited translation
        # actions only. Per-membership limits also restrict project and
        # component checks unless the caller explicitly accepts them.
        return allow_limited_without_language or not langs.membership_limited
    return language_id in langs.language_ids


def _get_language_scope_components(
    obj: ProjectLanguage | CategoryLanguage,
) -> list[tuple[int, int, bool]]:
    return list(
        obj.action_translation_set.values_list(
            "component_id", "component__project_id", "component__restricted"
        ).distinct()
    )


def _needs_language_scope_component_permissions(
    user: User, obj: ProjectLanguage | CategoryLanguage
) -> bool:
    return user.needs_component_restrictions_filter and (
        obj.has_restricted_action_translations
    )


def _has_project_language_permission(
    user: User,
    permission: str,
    project: Project,
    language_id: int,
    *,
    allow_limited_without_language: bool = False,
) -> bool:
    return any(
        _has_scoped_permission(
            permission,
            permissions,
            langs,
            language_id,
            allow_limited_without_language=allow_limited_without_language,
        )
        for permissions, langs in user.get_project_permissions(project)
    )


def _check_language_scope_permission(
    user: User,
    permission: str,
    obj: ProjectLanguage | CategoryLanguage,
    *,
    allow_limited_without_language: bool = False,
) -> bool:
    language_id = obj.language.id
    project = obj.project
    if not check_enforced_2fa(user, project):
        return False

    project_allowed = _has_project_language_permission(
        user,
        permission,
        project,
        language_id,
        allow_limited_without_language=allow_limited_without_language,
    )
    if project_allowed and not _needs_language_scope_component_permissions(user, obj):
        return obj.has_action_translations
    if not project_allowed and not user.component_permissions:
        return False

    components = _get_language_scope_components(obj)
    if not components:
        return False

    project_ids = {project_id for _component_id, project_id, _restricted in components}
    projects_by_id = {project.id: project}
    missing_project_ids = project_ids - projects_by_id.keys()
    if missing_project_ids:
        projects_by_id.update(Project.objects.in_bulk(missing_project_ids))

    project_permissions = {
        project_id: (
            project_allowed
            if project_id == project.id
            else _has_project_language_permission(
                user,
                permission,
                checked_project,
                language_id,
                allow_limited_without_language=allow_limited_without_language,
            )
        )
        for project_id, checked_project in projects_by_id.items()
    }

    for component_id, project_id, restricted in components:
        project = projects_by_id[project_id]
        if not check_enforced_2fa(user, project):
            return False
        component_allowed = any(
            _has_scoped_permission(
                permission,
                permissions,
                langs,
                language_id,
                allow_limited_without_language=allow_limited_without_language,
            )
            for permissions, langs in user.component_permissions.get(component_id, ())
        )
        if not component_allowed and (
            restricted or not project_permissions[project_id]
        ):
            return False
    return True


def register_perm(*perms: str):
    def wrap_perm(function: Callable[[User, str, Model], bool | PermissionResult]):
        for perm in perms:
            SPECIALS[perm] = function
        return function

    return wrap_perm


def check_global_permission(user: User, permission: str) -> bool:
    """Check whether the user has a global permission."""
    if user.is_superuser:
        return True
    return permission in user.global_permissions


def check_enforced_2fa(user: User, project: Project) -> bool:
    """Check whether the user has 2FA configured, in case it is enforced by the project."""
    return user.is_bot or not project.enforced_2fa or user.profile.has_2fa


def get_glossary_permission_denial(permission: str) -> str:
    if permission == "glossary.edit":
        return gettext("You do not have permission to edit glossary entries.")
    if permission == "glossary.add":
        return gettext("You do not have permission to add glossary entries.")
    if permission == "glossary.delete":
        return gettext("You do not have permission to delete glossary entries.")
    if permission == "glossary.upload":
        return gettext("You do not have permission to upload glossary entries.")
    return ""


@register_perm("meta:unit.direct_edit")
def check_direct_editing(
    user: User,
    permission: str,
    obj: Unit
    | Translation
    | ProjectLanguage
    | CategoryLanguage
    | Component
    | Category
    | Project,
) -> bool | PermissionResult:
    if isinstance(obj, Unit):
        obj = obj.translation
    if not isinstance(obj, Translation | ProjectLanguage | CategoryLanguage):
        return True
    if not obj.restrict_direct_editing:
        return True
    if check_permission(user, "unit.override", obj):
        return True
    if obj.enable_suggestions:
        return Denied(
            gettext(
                "Only privileged users can edit strings directly in this language "
                "because of its translation workflow. Add a suggestion instead."
            )
        )
    return Denied(
        gettext(
            "Only privileged users can edit strings directly in this language "
            "because of its translation workflow. Ask a project administrator for "
            "access."
        )
    )


def check_permission(
    user: User,
    permission: str,
    obj: PermissionObject,
    *,
    allow_limited_without_language: bool = False,
) -> bool:
    """Check whether user has an object-specific permission."""
    if user.is_superuser:
        return True
    if isinstance(obj, CategoryLanguage) and permission in {
        "announcement.add",
        "announcement.delete",
    }:
        # Announcements belong to the category's project, including when its
        # translations are displayed through links to another project's components.
        return (
            check_enforced_2fa(user, obj.project)
            and _has_project_language_permission(
                user, permission, obj.project, obj.language.pk
            )
            and (
                permission == "announcement.delete"
                or obj.language.translation_set.filter(
                    component_id__in=obj.category.get_component_ids_with_links()
                ).exists()
            )
        )
    if isinstance(obj, (ProjectLanguage, CategoryLanguage)):
        if permission == "project.edit":
            obj = obj.project
        else:
            return _check_language_scope_permission(
                user,
                permission,
                obj,
                allow_limited_without_language=allow_limited_without_language,
            )
    if isinstance(obj, Category):
        obj = obj.project
    if isinstance(obj, Workspace):
        return permission in user.workspace_permissions.get(obj.pk, set())
    if isinstance(obj, Project):
        return any(
            _has_scoped_permission(
                permission,
                permissions,
                langs,
                None,
                allow_limited_without_language=allow_limited_without_language,
            )
            for permissions, langs in user.get_project_permissions(obj)
        ) and check_enforced_2fa(user, obj)
    if isinstance(obj, ComponentList):
        return all(
            check_permission(
                user,
                permission,
                component,
                allow_limited_without_language=allow_limited_without_language,
            )
            and check_enforced_2fa(user, component.project)
            for component in obj.components.iterator()
        )
    if isinstance(obj, Component):
        return (
            (
                permission == "component.edit"
                and check_permission(user, "project.edit", obj.project)
            )
            or (
                not obj.restricted
                and any(
                    _has_scoped_permission(
                        permission,
                        permissions,
                        langs,
                        allow_limited_without_language=allow_limited_without_language,
                    )
                    for permissions, langs in user.get_project_permissions(obj.project)
                )
            )
            or any(
                _has_scoped_permission(
                    permission,
                    permissions,
                    langs,
                    allow_limited_without_language=allow_limited_without_language,
                )
                for permissions, langs in user.component_permissions.get(obj.pk, ())
            )
        ) and check_enforced_2fa(user, obj.project)
    if isinstance(obj, Unit):
        obj = obj.translation
    if isinstance(obj, Translation):
        lang = obj.language_id
        return (
            (
                not obj.component.restricted
                and any(
                    _has_scoped_permission(permission, permissions, langs, lang)
                    for permissions, langs in user.get_project_permissions(
                        obj.component.project
                    )
                )
            )
            or any(
                _has_scoped_permission(permission, permissions, langs, lang)
                for permissions, langs in user.component_permissions.get(
                    obj.component_id, ()
                )
            )
        ) and check_enforced_2fa(user, obj.component.project)
    msg = f"Permission {permission} does not support: {obj.__class__}: {obj!r}"
    raise TypeError(msg)


def get_repository_permission_components(
    obj: Translation | Component | Project,
) -> list[Component]:
    """Return the owners authorizing repository operations on an object."""
    cache_key = "_repository_permission_components"
    cached = obj.__dict__.get(cache_key)
    if cached is not None:
        return cached

    if isinstance(obj, Translation):
        component = obj.component
        owner_ids = {component.linked_component_id or component.pk}
    elif isinstance(obj, Component):
        owner_ids = {obj.linked_component_id or obj.pk}
    elif isinstance(obj, Project):
        components = list(
            {
                component.pk: component
                for scope in get_project_repository_scopes(obj)
                for component in scope.permission_components
            }.values()
        )
        obj.__dict__[cache_key] = components
        return components
    else:
        msg = f"Repository permission does not support: {obj.__class__}: {obj!r}"
        raise TypeError(msg)

    components = list(
        Component.objects.filter(pk__in=owner_ids)
        .select_related("project")
        .only(
            "id",
            "linked_component_id",
            "restricted",
            "project_id",
            "project__id",
            "project__access_control",
            "project__enforced_2fa",
        )
    )
    obj.__dict__[cache_key] = components
    return components


def get_project_repository_scopes(
    project: Project,
) -> tuple[ProjectRepositoryScope, ...]:
    """Group a project's components by the repository they affect."""
    cache_key = "_project_repository_scopes"
    cached = project.__dict__.get(cache_key)
    if cached is not None:
        return cached

    project_components_by_owner: dict[int, list[int]] = {}
    for component_id, linked_component_id in project.component_set.values_list(
        "pk", "linked_component_id"
    ):
        owner_id = linked_component_id or component_id
        project_components_by_owner.setdefault(owner_id, []).append(component_id)

    owner_ids = set(project_components_by_owner)
    components = list(
        Component.objects.filter(Q(pk__in=owner_ids) | Q(project=project)).prefetch(
            alerts=False
        )
    )
    components_by_id = {component.pk: component for component in components}
    scopes = tuple(
        ProjectRepositoryScope(
            repository=components_by_id[
                owner_id
                if owner_id in project_component_ids
                else project_component_ids[0]
            ],
            project_components=tuple(
                components_by_id[component_id] for component_id in project_component_ids
            ),
            permission_components=(components_by_id[owner_id],),
        )
        for owner_id, project_component_ids in project_components_by_owner.items()
    )
    project.__dict__[cache_key] = scopes
    return scopes


def _check_repository_permission(
    user: User,
    permission: str,
    components: Iterable[Component],
) -> bool:
    return all(
        component.linked_component_id is None
        and check_permission(user, permission, component)
        for component in components
    )


@register_perm(*REPOSITORY_PERMISSIONS)
def check_repository_permission(
    user: User,
    permission: str,
    obj: PermissionObject,
) -> bool:
    """Check permission on the owner of each affected repository."""
    if user.is_superuser:
        return True
    if not isinstance(obj, Translation | Component | Project):
        return check_permission(user, permission, obj)
    if isinstance(obj, Project):
        return bool(
            get_project_repository_selection(user, obj, (permission,)).repositories
        )
    return _check_repository_permission(
        user, permission, get_repository_permission_components(obj)
    )


def get_project_repository_selection(
    user: User,
    project: Project,
    permissions: Iterable[str],
) -> ProjectRepositorySelection:
    """Return repositories allowed by any of the requested permissions."""
    requested_permissions = tuple(permissions)
    repositories: list[Component] = []
    included_components: list[Component] = []
    skipped_components: list[Component] = []
    permission_blockers: dict[int, Component] = {}
    restrictions: list[ProjectRepositoryRestriction] = []

    for scope in get_project_repository_scopes(project):
        if any(
            _check_repository_permission(user, permission, scope.permission_components)
            for permission in requested_permissions
        ):
            # The permission was verified on the repository owner only, the
            # project component representing the repository might be hidden
            # from the user.
            repositories.append(
                next(
                    (
                        component
                        for component in (scope.repository, *scope.project_components)
                        if user.can_access_component(component)
                    ),
                    scope.permission_components[0],
                )
            )
            included_components.extend(scope.project_components)
            continue

        skipped_components.extend(scope.project_components)
        scope_blockers: list[Component] = []
        for component in scope.permission_components:
            if any(
                not check_permission(user, permission, component)
                for permission in requested_permissions
            ):
                permission_blockers[component.pk] = component
                scope_blockers.append(component)
        restrictions.append(
            ProjectRepositoryRestriction(
                project_components=tuple(
                    sorted(scope.project_components, key=lambda item: item.full_slug)
                ),
                permission_blockers=tuple(
                    sorted(scope_blockers, key=lambda item: item.full_slug)
                ),
            )
        )

    def component_order(component: Component) -> str:
        return component.full_slug

    return ProjectRepositorySelection(
        repositories=tuple(sorted(repositories, key=component_order)),
        included_components=tuple(sorted(included_components, key=component_order)),
        skipped_components=tuple(sorted(skipped_components, key=component_order)),
        permission_blockers=tuple(
            sorted(permission_blockers.values(), key=component_order)
        ),
        restrictions=tuple(restrictions),
    )


def filter_accessible_repository_components(
    user: User, components: Iterable[Component]
) -> tuple[Component, ...]:
    """Filter repository diagnostics to components visible to the user."""
    return tuple(
        component for component in components if user.can_access_component(component)
    )


def filter_accessible_repository_restrictions(
    user: User, restrictions: Iterable[ProjectRepositoryRestriction]
) -> tuple[ProjectRepositoryRestriction, ...]:
    """Filter repository restriction diagnostics to visible components."""
    return tuple(
        ProjectRepositoryRestriction(
            project_components=filter_accessible_repository_components(
                user, restriction.project_components
            ),
            permission_blockers=filter_accessible_repository_components(
                user, restriction.permission_blockers
            ),
        )
        for restriction in restrictions
    )


@register_perm("comment.resolve", "comment.delete", "suggestion.delete")
def check_delete_own(
    user: User, permission: str, obj: Comment | Suggestion
) -> bool | PermissionResult:
    if user.is_authenticated and obj.user == user:
        return True
    return check_permission(user, permission, obj.unit.translation)


@register_perm("unit.check")
def check_ignore_check(
    user: User, permission: str, check: Check
) -> bool | PermissionResult:
    if check.is_enforced():
        return False
    return check_permission(user, permission, check.unit.translation)


# ruff: ignore[complex-structure]
def check_can_edit(
    user: User,
    permission: str,
    obj: Translation
    | CategoryLanguage
    | Component
    | ProjectLanguage
    | Category
    | Project,
    *,
    is_vote: bool = False,
    direct_edit: bool = True,
    allow_limited_without_language: bool | None = None,
) -> bool | PermissionResult:
    translation = component = None

    if isinstance(obj, Translation):
        translation = obj
        component = obj.component
        project = component.project
    elif isinstance(obj, Component):
        component = obj
        project = component.project
    elif isinstance(obj, Category):
        project = obj.project
    elif isinstance(obj, Project):
        project = obj
    elif isinstance(obj, ProjectLanguage):
        project = obj.project
    elif isinstance(obj, CategoryLanguage):
        project = obj.category.project
    else:
        msg = f"Unknown object for permission check: {obj.__class__}"
        raise TypeError(msg)

    # Email is needed for user to be able to edit
    if user.is_authenticated and not user.email:
        return Denied(
            gettext("Can not perform this operation without an e-mail address.")
        )

    if project and not check_enforced_2fa(user, project):
        # This would later fail in check_permission, but we can give a nicer error
        # message here when checking this specifically.
        return Denied(
            gettext(
                "This project requires two-factor authentication; configure it in your profile."
            )
        )

    if component:
        # Check component lock
        if component.locked:
            return Denied(gettext("This translation is currently locked."))

        # Check contributor license agreement
        if (
            not user.is_bot
            and component.effective_agreement
            and not ContributorAgreement.objects.has_agreed(user, component)
        ):
            return Denied(
                gettext(
                    "Contributing to this translation requires agreeing to its contributor license agreement."
                )
            )

    # Perform usual permission check
    if allow_limited_without_language is None:
        allow_limited_without_language = isinstance(
            obj, (Translation, ProjectLanguage, CategoryLanguage)
        )
    if not check_permission(
        user,
        permission,
        obj,
        allow_limited_without_language=allow_limited_without_language,
    ):
        if not user.is_authenticated:
            # Signing in might help, but user still might need additional privileges
            return Denied(gettext("Sign in to save translations."))
        if component and component.restricted:
            if permission == "unit.review":
                return Denied(
                    gettext(
                        "You do not have permission to approve translations in this restricted component."
                    )
                )
            return Denied(
                gettext(
                    "You do not have permission to save translations in this restricted component."
                )
            )
        if permission == "unit.review":
            return Denied(
                gettext("You do not have permission to approve translations.")
            )
        if glossary_denial := get_glossary_permission_denial(permission):
            return Denied(glossary_denial)
        return Denied(
            gettext("You do not have permission to save translations in this project.")
        )

    # Special check for source strings (templates)
    if (
        translation
        and translation.is_template
        and not check_permission(user, "unit.template", obj)
    ):
        return Denied(gettext("You do not have permission to edit source strings."))

    if direct_edit and not (
        direct_edit_permission := check_direct_editing(
            user, "meta:unit.direct_edit", obj
        )
    ):
        return direct_edit_permission

    # Special checks for voting
    if is_vote and translation and not translation.suggestion_voting:
        return Denied(gettext("Suggestion voting is disabled."))
    if (
        not is_vote
        and translation
        and translation.suggestion_voting
        and translation.suggestion_autoaccept > 0
        and not check_permission(user, "unit.override", obj)
    ):
        return Denied(
            gettext(
                "This translation is configured for suggestion voting. Add a suggestion instead of saving a direct translation."
            )
        )

    # Billing limits
    if not project.paid:
        return Denied(gettext("Pay the bills to unlock this project."))

    return Allowed()


@register_perm("unit.review")
def check_unit_review(
    user: User,
    permission: str,
    obj: Unit
    | Translation
    | CategoryLanguage
    | Component
    | ProjectLanguage
    | Category
    | Project
    | Workspace,
    *,
    skip_enabled: bool = False,
) -> bool | PermissionResult:
    if isinstance(obj, Unit):
        obj = obj.translation
    if isinstance(obj, Workspace):
        return any(
            check_unit_review(user, permission, project, skip_enabled=skip_enabled)
            for project in user.allowed_projects.filter(workspace=obj)
        )
    if not skip_enabled:
        if isinstance(obj, Translation):
            if obj.is_readonly:
                return Denied(gettext("The translation is read-only."))
            if not obj.enable_review:
                if obj.is_source:
                    return Denied(gettext("Source-string reviews are turned off."))
                return Denied(gettext("Translation reviews are turned off."))
        else:
            if isinstance(obj, CategoryLanguage):
                project = obj.category.project
            elif isinstance(
                obj,
                Component | ProjectLanguage | Category,
            ):
                project = obj.project
            else:
                project = obj
            if not project.source_review and not project.translation_review:
                return Denied(gettext("Reviewing is turned off."))
    return check_can_edit(user, permission, obj)


@register_perm("unit.edit", "suggestion.accept")
def check_edit_approved(
    user: User,
    permission: str,
    obj: Unit
    | Translation
    | Component
    | Project
    | ProjectLanguage
    | CategoryLanguage
    | Category
    | Workspace,
    *,
    allow_limited_without_language: bool | None = None,
) -> bool | PermissionResult:
    component = None
    if isinstance(obj, Unit):
        unit = obj
        obj = unit.translation
        # Read-only check is unconditional as there is another one
        # in PluralTextarea.render
        if unit.readonly:
            if not unit.source_unit.translated:
                return Denied(gettext("The source string needs review."))
            return Denied(gettext("The string is read-only."))
        # Ignore approved state if review is not disabled. This might
        # happen after disabling them.
        if (
            unit.approved
            and obj.enable_review
            and not check_unit_review(user, "unit.review", obj, skip_enabled=True)
        ):
            return Denied(
                gettext(
                    "Only reviewers can change approved strings. Please add a suggestion if you think the string should be changed."
                )
            )
    if isinstance(obj, Workspace):
        return any(
            check_edit_approved(user, permission, project)
            for project in user.allowed_projects.filter(workspace=obj)
        )
    if isinstance(obj, Translation):
        component = obj.component
        if obj.is_readonly:
            return Denied(gettext("The translation is read-only."))
    elif isinstance(obj, Component):
        component = obj
    if component is not None and component.is_glossary:
        permission = "glossary.edit"
    return check_can_edit(
        user,
        permission,
        obj,
        allow_limited_without_language=allow_limited_without_language,
    )


def check_manage_units(
    translation: Translation, component: Component
) -> PermissionResult:
    if not isinstance(component, Component):
        return Denied("Invalid scope")
    source = translation.is_source
    template = component.has_template()
    # Add only to source in monolingual
    if not source and template:
        return Denied(gettext("Add the string to the source language instead."))
    # Check if adding is generally allowed
    if not component.manage_units or (template and not component.edit_template):
        return Denied(
            gettext("Adding strings is disabled in the component configuration.")
        )
    return Allowed()


def check_affected_approved_units(user: User, unit: Unit) -> PermissionResult | None:
    """Require reviewer rights for approved units affected by an operation."""
    if unit.translation.is_source:
        return check_approved_unit_changes(user, unit.unit_set.all())
    if unit.approved or (
        unit.state == STATE_READONLY and unit.original_state == STATE_APPROVED
    ):
        return check_approved_translations(user, (unit.translation,))
    return None


def check_approved_unit_changes(
    user: User, units: QuerySet[Unit]
) -> PermissionResult | None:
    """Check all languages whose approved units a source change affects."""
    # check_unit_review can read the category's inherited agreement.
    affected = list(
        Translation.objects.filter(
            pk__in=units.filter(
                Q(state=STATE_APPROVED)
                | Q(state=STATE_READONLY, original_state=STATE_APPROVED)
            ).values("translation_id")
        ).select_related(
            "language", "component__category", "component__project__workspace"
        )
    )
    components: dict[int, Component] = {}
    projects: dict[int, Project] = {}
    project_languages: dict[int, dict[int, Language]] = {}
    for translation in affected:
        component = components.setdefault(
            translation.component_id, translation.component
        )
        project = projects.setdefault(component.project_id, component.project)
        component.project = project
        translation.component = component
        project_languages.setdefault(project.pk, {})[translation.language_id] = (
            translation.language
        )
    for project_id, languages in project_languages.items():
        project = projects[project_id]
        project.project_languages.preload_workflow_settings(
            project.project_languages[language] for language in languages.values()
        )
    return check_approved_translations(user, affected)


def check_approved_translations(
    user: User, affected: Iterable[Translation]
) -> PermissionResult | None:
    for translation in affected:
        if translation.enable_review and not check_unit_review(
            user, "unit.review", translation, skip_enabled=True
        ):
            return Denied(gettext("Only reviewers can change approved strings."))
    return None


@register_perm("meta:unit.edit_source")
def check_unit_edit_source(
    user: User, permission: str, obj: Unit
) -> bool | PermissionResult:
    from weblate.formats.source_edit import editable_fields  # ruff: ignore[import-outside-top-level]

    source = obj.source_unit
    translation = source.translation
    component = translation.component
    if not component.manage_units or (
        component.has_template() and not component.edit_template
    ):
        return Denied(
            gettext(
                "Editing source strings is disabled in the component configuration."
            )
        )
    if component.intermediate or not editable_fields(
        component.file_format,
        monolingual=component.has_template(),
        file_format_params=component.file_format_params,
    ):
        return Denied(gettext("The file format does not support this."))
    if (
        "read-only" in Flags(source.extra_flags, source.flags)
        or "read-only" in component.all_flags
    ):
        return Denied(gettext("The string is read-only."))
    if component.is_glossary and not user.has_perm("glossary.edit", translation):
        return Denied(gettext("You do not have permission to edit this glossary."))
    allowed = check_can_edit(user, "unit.template", translation)
    if not allowed:
        return allowed
    denied = check_affected_approved_units(user, source)
    return denied if denied is not None else allowed


@register_perm("unit.delete")
def check_unit_delete(
    user: User, permission: str, obj: Unit | Translation
) -> bool | PermissionResult:
    unit = None
    if isinstance(obj, Unit):
        unit = obj
        if (
            obj.translation.component.is_glossary
            and not obj.translation.is_source
            and "terminology" in obj.all_flags
        ):
            return Denied(
                gettext(
                    "Cannot remove terminology translation. Remove the source string instead."
                )
            )
        obj = obj.translation
    component = obj.component
    # Check if removing is generally allowed
    can_manage = check_manage_units(obj, component)
    if not can_manage:
        return can_manage

    # Does file format support removing?
    if not component.file_format_cls.can_delete_unit:
        return Denied(gettext("The file format does not support this."))

    if component.is_glossary:
        permission = "glossary.delete"
    allowed = check_can_edit(user, permission, obj)
    if not allowed or unit is None:
        return allowed
    denied = check_affected_approved_units(user, unit)
    return denied if denied is not None else allowed


@register_perm("unit.add")
def check_unit_add(
    user: User, permission: str, translation: Translation
) -> bool | PermissionResult:
    component = translation.component
    # Check if adding is generally allowed
    can_manage = check_manage_units(translation, component)
    if not can_manage:
        return can_manage

    # Does file format support adding?
    if not component.file_format_cls.can_add_unit:
        return Denied(gettext("The file format does not support this."))

    if component.is_glossary:
        if (
            component.glossary_term_review
            and translation.is_source
            and not user.has_perm("glossary.terminology", translation)
        ):
            return Denied(
                gettext("Propose this source term for review before adding it.")
            )
        permission = "glossary.add"

    return check_can_edit(user, permission, translation)


@register_perm("translation.add")
def check_translation_add(
    user: User, permission: str, obj: Component | Project | Translation
) -> bool | PermissionResult:
    if isinstance(obj, Translation):
        component = obj.component
        component_permission = check_translation_add(user, permission, component)
        if not component_permission:
            return component_permission
        if not check_permission(user, permission, obj):
            return False
        if (
            not user.is_bot
            and component.effective_agreement
            and not ContributorAgreement.objects.has_agreed(user, component)
        ):
            return ContributorAgreementDenied(
                gettext(
                    "Contributing to this translation requires agreeing to its contributor license agreement."
                )
            )
        return True
    if (
        isinstance(obj, Component)
        and obj.effective_new_lang == "none"
        and not obj.can_add_new_language(user, fast=True)
    ):
        return Denied(
            gettext(
                "Adding new translations is turned off in the component configuration."
            )
        )
    if obj.locked:
        return Denied(gettext("This component is currently locked."))
    return check_permission(user, permission, obj)


@register_perm("translation.auto", "unit.bulk_edit")
def check_autotranslate(
    user: User,
    permission: str,
    translation: Unit
    | Translation
    | CategoryLanguage
    | Component
    | ProjectLanguage
    | Project
    | Workspace,
) -> bool | PermissionResult:
    if isinstance(translation, Unit):
        translation = translation.translation
    if isinstance(translation, Workspace):
        if permission == "unit.bulk_edit":
            return any(
                check_autotranslate(user, permission, item)
                for item in Translation.objects.filter(
                    component__project__in=user.allowed_projects.filter(
                        workspace=translation
                    )
                ).select_related("component", "component__project", "language")
            )
        return any(
            check_autotranslate(user, permission, project)
            for project in user.allowed_projects.filter(workspace=translation)
        )
    if isinstance(translation, Translation) and (
        (translation.is_source and not translation.component.intermediate)
        or translation.is_readonly
    ):
        return False
    return check_can_edit(
        user,
        permission,
        translation,
        direct_edit=permission != "translation.auto",
    )


@register_perm("suggestion.vote")
def check_suggestion_vote(
    user: User, permission: str, obj: Unit | Translation
) -> bool | PermissionResult:
    if isinstance(obj, Unit):
        obj = obj.translation
    return check_can_edit(user, permission, obj, is_vote=True, direct_edit=False)


@register_perm("suggestion.add")
def check_suggestion_add(
    user: User,
    permission: str,
    obj: Unit | Translation | ProjectLanguage | CategoryLanguage,
) -> bool | PermissionResult:
    if isinstance(obj, Unit):
        if obj.readonly:
            return Denied(gettext("The string is read-only."))
        obj = obj.translation
    if obj.is_readonly:
        return Denied(gettext("The translation is read-only."))
    if not obj.enable_suggestions:
        return Denied(
            gettext(
                "Suggestions are turned off for this language. Ask a project "
                "administrator to enable them."
            )
        )
    # Check contributor license agreement
    if (
        not user.is_bot
        and isinstance(obj, Translation)
        and obj.component.effective_agreement
        and not ContributorAgreement.objects.has_agreed(user, obj.component)
    ):
        return False
    return check_permission(user, permission, obj)


def _category_component_filter(category: Category) -> Q:
    return (
        Q(category=category)
        | Q(category__category=category)
        | Q(category__category__category=category)
    )


def _category_link_filter(category: Category) -> Q:
    return (
        Q(category=category)
        | Q(category__category=category)
        | Q(category__category__category=category)
    )


def _category_translation_filter(category: Category) -> Q:
    return Q(component_id__in=category.get_component_ids_with_links())


def _has_upload_scope_permission(
    scoped_permissions: Iterable[tuple[set[str], PermissionLanguageScope | None]],
    language_id: int | None = None,
) -> bool:
    return any(
        _has_scoped_permission(
            permission,
            permissions,
            langs,
            language_id,
            allow_limited_without_language=True,
        )
        for permissions, langs in scoped_permissions
        for permission in UPLOAD_SCOPE_PERMISSIONS
    )


def _get_upload_child_translations(
    obj: Component | ProjectLanguage | CategoryLanguage | Category | Project,
) -> TranslationQuerySet:
    translations = Translation.objects.filter(component__locked=False)
    if isinstance(obj, ProjectLanguage | CategoryLanguage):
        translations = translations.filter(language_id=obj.language.pk)
        obj = obj.project if isinstance(obj, ProjectLanguage) else obj.category

    if isinstance(obj, Component):
        translations = translations.filter(component=obj)
    elif isinstance(obj, Category):
        translations = translations.filter(_category_translation_filter(obj))
    else:
        linked_components = ComponentLink.objects.filter(project=obj).values(
            "component_id"
        )
        translations = translations.filter(
            Q(component__project=obj) | Q(component_id__in=linked_components)
        )
    return translations


def _get_user_upload_component_ids(user: User, language_id: int | None) -> set[int]:
    return {
        component_id
        for component_id, scoped_permissions in user.component_permissions.items()
        if _has_upload_scope_permission(scoped_permissions, language_id)
    }


def _has_upload_component_scope(
    user: User,
    obj: Component | ProjectLanguage | CategoryLanguage | Category | Project,
    language_id: int | None,
) -> bool:
    component_ids = _get_user_upload_component_ids(user, language_id)
    if not component_ids:
        return False

    if isinstance(obj, Component):
        return obj.pk in component_ids

    if isinstance(obj, Project | ProjectLanguage):
        project = obj if isinstance(obj, Project) else obj.project
        components = Component.objects.filter(pk__in=component_ids).filter(
            Q(project=project) | Q(links=project)
        )
        if language_id is not None:
            components = components.filter(translation__language_id=language_id)
        return components.exists()

    category = obj if isinstance(obj, Category) else obj.category
    own_components = Component.objects.filter(pk__in=component_ids).filter(
        _category_component_filter(category)
    )
    if language_id is not None:
        own_components = own_components.filter(translation__language_id=language_id)
    if own_components.exists():
        return True

    shared_links = ComponentLink.objects.filter(
        _category_link_filter(category), component_id__in=component_ids
    )
    if language_id is not None:
        shared_links = shared_links.filter(
            component__translation__language_id=language_id
        )
    return shared_links.exists()


def _has_upload_scope(
    user: User,
    obj: Component | ProjectLanguage | CategoryLanguage | Category | Project,
) -> bool:
    if user.is_superuser:
        return True

    if isinstance(obj, Component):
        language_id = None
        project = obj.project
    elif isinstance(obj, ProjectLanguage | CategoryLanguage):
        language_id = obj.language.id
        project = obj.project
    elif isinstance(obj, Category):
        language_id = None
        project = obj.project
    else:
        language_id = None
        project = obj

    return _has_upload_scope_permission(
        user.get_project_permissions(project), language_id
    ) or _has_upload_component_scope(user, obj, language_id)


def _bind_upload_child_scope(
    obj: Component | ProjectLanguage | CategoryLanguage | Category | Project,
    translation: Translation,
) -> None:
    if isinstance(obj, Component):
        if translation.component_id == obj.pk:
            translation.component = obj
            _bind_upload_child_workflow_settings(obj.project, translation)
        return

    project = obj if isinstance(obj, Project) else obj.project
    if translation.component.project_id == project.pk:
        translation.component.project = project
        _bind_upload_child_workflow_settings(project, translation)


def _bind_upload_child_workflow_settings(
    project: Project, translation: Translation
) -> None:
    project_language = project.project_languages.data.get(translation.language_id)
    if (
        project_language is not None
        and "workflow_settings" in project_language.__dict__
    ):
        translation.__dict__["workflow_settings"] = project_language.workflow_settings


def _has_upload_child(
    user: User,
    obj: Component | ProjectLanguage | CategoryLanguage | Category | Project,
) -> bool:
    if not _has_upload_scope(user, obj):
        return False

    # Category inheritance can reach the workspace through any category level.
    workspaces = Workspace.objects.defer_huge()
    translations = (
        _get_upload_child_translations(obj)
        .order_by("pk")
        .prefetch(alerts=False)
        .prefetch_related(
            Prefetch("component__category__project__workspace", queryset=workspaces),
            Prefetch(
                "component__category__category__project__workspace", queryset=workspaces
            ),
            Prefetch(
                "component__category__category__category__project__workspace",
                queryset=workspaces,
            ),
        )
    )
    remaining = translations
    while True:
        batch = list(remaining[:UPLOAD_CHECK_BATCH_SIZE])
        for translation in batch:
            _bind_upload_child_scope(obj, translation)
            if user.has_perm("upload.perform", translation):
                return True
        if len(batch) < UPLOAD_CHECK_BATCH_SIZE:
            return False
        remaining = translations.filter(pk__gt=batch[-1].pk)


@register_perm("upload.perform")
def check_upload(
    user: User,
    permission: str,
    obj: Translation
    | Component
    | ProjectLanguage
    | CategoryLanguage
    | Category
    | Project,
) -> bool | PermissionResult:
    """
    Check whether user can perform any upload operation.

    The actual check for the method is implemented in
    weblate.trans.util.check_upload_method_permissions.
    """
    if not user.is_authenticated:
        return Denied(gettext("You need to log in to upload translations."))
    if isinstance(obj, Translation):
        # Source upload
        if obj.is_source and not user.has_perm("source.edit", obj):
            return Denied(gettext("You do not have permission to edit source strings."))
        # Bilingual source translations
        if (
            obj.is_source
            and not obj.is_template
            and not issubclass(obj.component.file_format_cls, BilingualUpdateMixin)
        ):
            return Denied(
                gettext("The file format does not support updating source strings.")
            )
        if obj.component.is_glossary:
            permission = "glossary.upload"
        return check_can_edit(user, permission, obj, direct_edit=False) and (
            # Normal upload
            check_edit_approved(user, "unit.edit", obj)
            # Suggestion upload
            or check_suggestion_add(user, "suggestion.add", obj)
            # Add upload
            or (
                check_direct_editing(user, "meta:unit.direct_edit", obj)
                and check_suggestion_add(user, "unit.add", obj)
            )
            # Source upload
            or (
                obj.is_source
                and check_direct_editing(user, "meta:unit.direct_edit", obj)
            )
        )

    with start_span(op="auth.upload_availability"):
        return _has_upload_child(user, obj)


@register_perm("machinery.view")
def check_machinery(
    user: User, permission: str, obj: Translation | Component | Project
) -> bool | PermissionResult:
    # No machinery for source without intermediate language
    if (
        isinstance(obj, Translation)
        and obj.is_source
        and not obj.component.intermediate
    ):
        return False

    # Check the actual machinery.view permission
    if not check_permission(user, permission, obj):
        return False

    # Only show machinery to users allowed to translate or suggest
    return check_edit_approved(user, "unit.edit", obj) or check_suggestion_add(
        user, "suggestion.add", obj
    )


@register_perm("translation.delete")
def check_translation_delete(
    user: User,
    permission: str,
    obj: Translation | CategoryLanguage | ProjectLanguage | Component,
) -> bool | PermissionResult:
    if (
        isinstance(obj, (Translation, CategoryLanguage, ProjectLanguage))
        and obj.is_source
    ):
        return False
    if isinstance(obj, Translation):
        locked = obj.component.locked
    elif isinstance(obj, (CategoryLanguage, ProjectLanguage)):
        locked = obj.action_translation_set.filter(component__locked=True).exists()
    else:
        locked = obj.locked
    if locked:
        return Denied(gettext("This component is currently locked."))
    return check_permission(user, permission, obj)


@register_perm("reports.view", "change.download")
def check_possibly_global(
    user: User,
    permission: str,
    obj: Language | Translation | Component | Project | Category | Workspace,
) -> bool | PermissionResult:
    if obj is None or isinstance(obj, Language):
        return user.is_superuser
    if (
        permission == "reports.view"
        and isinstance(obj, Workspace)
        and not (user.is_superuser or user.is_bot or user.profile.has_2fa)
        and obj.projects.filter(enforced_2fa=True).exists()
    ):
        return False
    return check_permission(user, permission, obj)


@register_perm("meta:vcs.view")
def check_repository_view(user: User, permission: str, obj: Component) -> bool:
    """Require access to the source of linked repository information."""
    if not check_permission(user, "vcs.view", obj):
        return False
    source = obj.linked_component
    return source is None or (
        source.linked_component_id is None
        and user.can_access_component(source)
        and check_permission(user, "vcs.view", source)
    )


@register_perm("meta:vcs.status")
def check_repository_status(
    user: User, permission: str, obj: Translation | Component | Project
) -> bool | PermissionResult:
    if user.is_superuser:
        return True
    if isinstance(obj, Project):
        return any(
            check_permission(user, repository_permission, obj)
            for repository_permission in REPOSITORY_PERMISSIONS
        ) or bool(
            get_project_repository_selection(
                user, obj, REPOSITORY_PERMISSIONS
            ).repositories
        )
    return any(
        check_repository_permission(user, repository_permission, obj)
        for repository_permission in REPOSITORY_PERMISSIONS
    )


@register_perm("meta:vcs.maintenance")
def check_repository_maintenance(
    user: User, permission: str, obj: Translation | Component | Project
) -> bool:
    """Allow local repository managers to see owner permission guidance."""
    permission_obj = obj.component if isinstance(obj, Translation) else obj
    return bool(check_repository_status(user, permission, obj)) or any(
        check_permission(user, repository_permission, permission_obj)
        for repository_permission in REPOSITORY_PERMISSIONS
    )


@register_perm("meta:team.edit")
def check_team_edit(
    user: User, permission: str, obj: Group | Project | Workspace
) -> bool:
    # ruff: ignore[import-outside-top-level]
    from weblate.auth.models import Group

    return (
        check_global_permission(user, "group.edit")
        or (
            isinstance(obj, Group)
            and obj.defining_project
            and check_permission(user, "project.permissions", obj.defining_project)
        )
        or (
            isinstance(obj, Group)
            and obj.defining_workspace
            and check_permission(user, "workspace.edit_members", obj.defining_workspace)
        )
        or (
            isinstance(obj, Project)
            and check_permission(user, "project.permissions", obj)
        )
        or (
            isinstance(obj, Workspace)
            and check_permission(user, "workspace.edit_members", obj)
        )
    )


@register_perm("meta:team.users")
def check_team_edit_users(
    user: User, permission: str, obj: Group | Project | Workspace
) -> bool | PermissionResult:
    # ruff: ignore[import-outside-top-level]
    from weblate.auth.models import Group, UserBlock

    if check_team_edit(user, permission, obj):
        return True
    if (
        not isinstance(obj, Group)
        or not user.effective_administered_groups().filter(pk=obj.pk).exists()
    ):
        return False
    if obj.enforced_2fa and not (user.is_bot or user.profile.has_2fa):
        return False

    if obj.defining_workspace_id:
        project_scope = Q(workspace_id=obj.defining_workspace_id)
    elif (
        obj.project_selection == SELECTION_COMPONENT_LIST or obj.componentlists.exists()
    ):
        project_scope = Q(component__componentlist__in=obj.componentlists.all())
    elif obj.components.exists():
        project_scope = Q(component__in=obj.components.all())
    elif obj.defining_project_id:
        project_scope = Q(pk=obj.defining_project_id)
    elif obj.project_selection == SELECTION_ALL:
        project_scope = Q()
    elif obj.project_selection == SELECTION_ALL_PUBLIC:
        project_scope = Q(access_control=Project.ACCESS_PUBLIC)
    elif obj.project_selection == SELECTION_ALL_PROTECTED:
        project_scope = Q(access_control=Project.ACCESS_PROTECTED)
    else:
        project_scope = Q(pk__in=obj.projects.values("pk"))

    active_blocks = UserBlock.objects.filter(user=user).filter(
        Q(expiry__isnull=True) | Q(expiry__gt=timezone.now())
    )
    restrictions = Q(pk__in=active_blocks.values("project_id"))
    if not user.is_bot and not user.profile.has_2fa:
        restrictions |= Q(enforced_2fa=True)
    return not Project.objects.filter(project_scope).filter(restrictions).exists()


@register_perm("meta:billing.view")
def check_billing_view(
    user: User, permission: str, obj: Billing | Project
) -> bool | PermissionResult:
    if user.has_perm("billing.manage"):
        return True

    billings: list[Billing] | QuerySet[Billing]
    # We check Billing by hasattr to avoid importing optional Django app. To make type
    # checker understand this, there is negative check on Project and cast in the
    # check_permission call.
    if hasattr(obj, "all_projects") and not isinstance(obj, Project):
        billings = [obj]
    else:
        billings = obj.billings

    return any(
        billing.workspace_id
        and check_permission(user, "workspace.edit", billing.workspace)
        for billing in billings
    )


def billing_plan_allows_access_control(project: Project) -> bool:
    """Return whether the billing plan allows private access control."""
    return "weblate.billing" not in settings.INSTALLED_APPS or any(
        billing.plan.change_access_control for billing in project.billings
    )


def billing_allows_access_control(project: Project) -> bool:
    """Return whether billing allows changing project access control."""
    return bool(project.access_control) or billing_plan_allows_access_control(project)


@register_perm("billing:project.permissions")
def check_billing_project_permissions(
    user: User, permission: str, obj: Project
) -> bool | PermissionResult:
    if user.is_superuser:
        return True
    if not billing_allows_access_control(obj):
        return False
    return check_permission(user, "project.permissions", obj)


@register_perm("billing:component.permissions")
def check_billing_component_permissions(
    user: User, permission: str, obj: Component
) -> PermissionResult:
    """Return whether user can change component restricted access."""
    if user.is_superuser:
        return Allowed()
    if obj.project_id is None:
        return Denied(
            gettext(
                "Create the component and grant yourself explicit access before enabling restricted access."
            )
        )
    if (
        obj.pk is None or not obj.restricted
    ) and not billing_plan_allows_access_control(obj.project):
        return Denied(
            gettext("The billing plan does not allow private access control.")
        )
    if check_permission(user, "project.edit", obj.project):
        return Allowed()
    if obj.pk is None:
        return Denied(
            gettext(
                "Create the component and grant yourself explicit access before enabling restricted access."
            )
        )
    if not any(
        _has_scoped_permission("component.edit", permissions, languages)
        for permissions, languages in user.component_permissions.get(obj.pk, ())
    ):
        return Denied(
            gettext(
                "You need explicit access to this component before enabling restricted access; otherwise, you would lock yourself out."
            )
        )
    return Allowed()


@register_perm("announcement.delete")
def check_announcement_delete(
    user: User,
    permission: str,
    obj: Announcement
    | Project
    | ProjectLanguage
    | CategoryLanguage
    | Category
    | Component
    | None,
) -> bool | PermissionResult:
    if isinstance(obj, Announcement):
        if obj.component_id is not None:
            if obj.language_id is not None:
                try:
                    translation = obj.component.translation_set.get(
                        language_id=obj.language_id
                    )
                except Translation.DoesNotExist:
                    return False
                return check_permission(user, permission, translation)
            obj = obj.component
        elif obj.category is not None:
            obj = (
                CategoryLanguage(obj.category, obj.language)
                if obj.language is not None
                else obj.category
            )
        elif obj.language_id is not None:
            if obj.project_id is not None:
                obj = ProjectLanguage(obj.project, obj.language)
            else:
                obj = None
        else:
            obj = obj.project

    if obj is None:
        return check_global_permission(user, permission)
    return check_permission(user, permission, obj)


# This does not exist for real
@register_perm("meta:unit.flag")
def check_unit_flag(
    user: User, permission: str, obj: Unit | Translation
) -> bool | PermissionResult:
    if isinstance(obj, Unit):
        obj = obj.translation
    if not obj.component.is_glossary:
        return user.has_perm("source.edit", obj)

    return check_can_edit(user, "glossary.edit", obj)


@register_perm("memory.edit", "memory.delete")
def check_memory_perms(
    user: User, permission: str, memory: Memory | Project
) -> bool | PermissionResult:
    # ruff: ignore[import-outside-top-level]
    from weblate.memory.models import Memory

    if isinstance(memory, Memory):
        for scope in memory.get_scope_list():
            if scope.user_id == user.id:
                return True
            if scope.project_id:
                project = scope.project
                if project is not None and check_permission(user, permission, project):
                    return True
            if scope.workspace_id:
                source_project = scope.source_project
                if source_project is not None and check_permission(
                    user, permission, source_project
                ):
                    return True
                if scope.workspace is not None and check_permission(
                    user, permission, scope.workspace
                ):
                    return True
        return check_global_permission(user, "memory.manage")

    project = memory
    if project is None:
        return check_global_permission(user, "memory.manage")
    return check_permission(user, permission, project)
