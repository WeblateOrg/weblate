# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import uuid
from collections import defaultdict
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from datetime import timedelta
from functools import cache as functools_cache
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Self, TypedDict, cast

import regex
from appconf import AppConf
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.hashers import make_password, verify_password
from django.contrib.auth.models import Group as DjangoGroup
from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator as DjangoEmailValidator
from django.core.validators import MinValueValidator
from django.db import IntegrityError, connections, models, router, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, UniqueConstraint
from django.db.models.functions import Upper
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.http import Http404, HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy, pgettext

from weblate.auth.data import (
    ACL_GROUPS,
    ANONYMOUS_USER,
    GLOBAL_PERM_NAMES,
    INTERNAL_BOT,
    PERMISSION_NAMES,
    PROJECT_BOT,
    REGULAR_USER,
    ROLES,
    SELECTION_ALL,
    SELECTION_ALL_PROTECTED,
    SELECTION_ALL_PUBLIC,
    SELECTION_COMPONENT_LIST,
    SELECTION_MANUAL,
    SITE_BOT,
    WORKSPACE_SCOPED_PERM_NAMES,
)
from weblate.auth.permissions import (
    SPECIALS,
    PermissionLanguageScope,
    check_global_permission,
    check_permission,
)
from weblate.auth.utils import (
    TeamNameAllocator,
    create_anonymous,
    format_address,
    is_django_permission,
    migrate_groups,
    migrate_permissions,
    migrate_roles,
)
from weblate.lang.models import Language
from weblate.logger import LOGGER
from weblate.trans.defines import EMAIL_LENGTH, FULLNAME_LENGTH, USERNAME_LENGTH
from weblate.trans.fields import RegexField
from weblate.trans.models import Category, Component, ComponentList, Project
from weblate.utils.decorators import disable_for_loaddata
from weblate.utils.email import email_key, email_key_expression
from weblate.utils.fields import EmailField, UsernameField
from weblate.utils.regex import REGEX_TIMEOUT, compile_regex, regex_match
from weblate.utils.search import parse_query
from weblate.utils.tracing import start_span
from weblate.utils.validators import (
    CRUD_RE,
    validate_fullname,
    validate_username,
)

from . import defaults as auth_defaults

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from django_otp.models import Device
    from social_core.backends.base import BaseAuth

    from weblate.accounts.models import Subscription
    from weblate.accounts.strategy import WeblateStrategy
    from weblate.auth.results import PermissionResult
    from weblate.trans.models.project import ProjectQuerySet
    from weblate.utils.stats import CategoryLanguage, ProjectLanguage
    from weblate.wladmin.models import SupportStatusDict

    SimplePermissionList = list[tuple[set[str], PermissionLanguageScope | None]]

    # This is SimplePermissionList with additional None instead of permissions
    # to indicate user block
    PermissionList = list[tuple[set[str] | None, PermissionLanguageScope | None]]

    PermissionCacheType = dict[int, PermissionList]
    SimplePermissionCacheType = dict[int, SimplePermissionList]
    ClaScope = Literal["category", "component", "project", "workspace"]
    ClaCacheKey = tuple[int | None, ClaScope, int | uuid.UUID | None]
    ClaCache = dict[ClaCacheKey, bool]

    class PermissionsDictType(TypedDict):
        projects: PermissionCacheType
        components: SimplePermissionCacheType
        workspaces: dict[uuid.UUID, set[str]]


@dataclass(slots=True)
class CachedPermissionMembership:
    defining_project_id: int | None
    defining_workspace_id: uuid.UUID | None
    project_selection: int
    language_selection: int
    enforced_2fa: bool
    limit_language_ids: set[int]
    language_ids: set[int]
    permission_codenames: set[str]
    componentlist_component_values: set[tuple[int, int]]
    has_componentlists: bool
    has_components: bool
    component_values: set[tuple[int, int]]
    project_ids: set[int]

    def allows_project(self, project_id: int) -> bool:
        return (
            self.defining_project_id is None or project_id == self.defining_project_id
        )


class Permission(models.Model):
    codename = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=200)

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Permission"
        verbose_name_plural = "Permissions"

    def __str__(self) -> str:
        name = gettext(self.name)
        if self.codename in GLOBAL_PERM_NAMES:
            return gettext("%s (site-wide permission)") % name
        return name


class RoleQuerySet(models.QuerySet["Role", "Role"]):
    def without_global_permissions(self) -> Self:
        return self.exclude(
            pk__in=self.model.objects.filter(
                permissions__codename__in=GLOBAL_PERM_NAMES
            ).values("pk")
        )

    def without_workspace_permissions(self) -> Self:
        return self.exclude(
            pk__in=self.model.objects.filter(
                permissions__codename__startswith="workspace."
            ).values("pk")
        )

    def assignable_to_project_team(self) -> Self:
        return (
            self.without_global_permissions().without_workspace_permissions().distinct()
        )

    def assignable_to_workspace_team(self) -> Self:
        disallowed_permissions = (
            PERMISSION_NAMES | GLOBAL_PERM_NAMES
        ) - WORKSPACE_SCOPED_PERM_NAMES
        return (
            self.filter(permissions__codename__in=WORKSPACE_SCOPED_PERM_NAMES)
            .exclude(
                pk__in=self.model.objects.filter(
                    permissions__codename__in=disallowed_permissions
                ).values("pk")
            )
            .distinct()
        )

    def assignable_to_team(self, team: Group) -> Self:
        if team.defining_project_id:
            return self.assignable_to_project_team()
        if team.defining_workspace_id:
            return self.assignable_to_workspace_team()
        return self.all()


class Role(models.Model):
    name = models.CharField(
        verbose_name=gettext_lazy("Name"), max_length=200, unique=True
    )
    permissions = models.ManyToManyField(
        Permission,
        verbose_name=gettext_lazy("Permissions"),
        blank=True,
        help_text=gettext_lazy("Choose permissions granted to this role."),
    )

    objects = RoleQuerySet.as_manager()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Role"
        verbose_name_plural = "Roles"

    def __str__(self) -> str:
        return pgettext("Access-control role", self.name)

    @property
    def is_builtin(self) -> bool:
        return self.name in dict(ROLES)

    @property
    def is_customized(self) -> bool:
        defaults = dict(ROLES).get(self.name)
        return defaults is not None and {
            permission.codename for permission in self.permissions.all()
        } != set(defaults)

    def reset_permissions(self) -> None:
        defaults = dict(ROLES).get(self.name)
        if defaults is None:
            msg = "Only built-in roles can be reset."
            raise ValueError(msg)
        with transaction.atomic(using=self._state.db):
            self.permissions.set(
                Permission.objects.using(self._state.db).filter(codename__in=defaults)
            )


def _fetch_relation_ids(
    through: type[models.Model],
    source_field: str,
    target_field: str,
    source_ids: Iterable[int],
    using: str | None = None,
) -> defaultdict[int, set[int]]:
    source_ids = set(source_ids)
    result: defaultdict[int, set[int]] = defaultdict(set)
    if not source_ids:
        return result

    for source_id, target_id in (
        through.objects.using(using)
        .filter(**{f"{source_field}__in": source_ids})
        .values_list(source_field, target_field)
    ):
        result[source_id].add(target_id)
    return result


def _fetch_role_permissions(
    role_ids: Iterable[int], using: str | None = None
) -> defaultdict[int, set[str]]:
    role_ids = set(role_ids)
    result: defaultdict[int, set[str]] = defaultdict(set)
    if not role_ids:
        return result

    for role_id, codename in (
        Role.permissions.through.objects.using(using)
        .filter(role_id__in=role_ids)
        .values_list("role_id", "permission__codename")
    ):
        result[role_id].add(codename)
    return result


def _fetch_component_values(
    through: type[models.Model],
    source_field: str,
    source_ids: Iterable[int],
    using: str | None = None,
) -> defaultdict[int, set[tuple[int, int]]]:
    source_ids = set(source_ids)
    result: defaultdict[int, set[tuple[int, int]]] = defaultdict(set)
    if not source_ids:
        return result

    for source_id, component_id, project_id in (
        through.objects.using(using)
        .filter(**{f"{source_field}__in": source_ids})
        .values_list(source_field, "component_id", "component__project_id")
    ):
        result[source_id].add((component_id, project_id))
    return result


def validate_component_project_move(component_ids: Iterable[int]) -> None:
    """Do not move components while project teams still assign them."""
    if Group.objects.filter(
        defining_project__isnull=False, components__pk__in=component_ids
    ).exists():
        raise ValidationError(
            {
                "project": gettext(
                    "Remove the component from project teams before moving it to another project."
                )
            }
        )


def validate_component_deletion(
    component_ids: Iterable[int],
    *,
    using: str | None = None,
    deleting_project_ids: Iterable[int] = (),
) -> None:
    """Keep deleting components from widening an assigned team's scope."""
    component_ids = set(component_ids)
    if not component_ids:
        return
    affected = set(
        Group.objects.using(using)
        .filter(components__pk__in=component_ids, componentlists__isnull=True)
        .exclude(defining_project_id__in=deleting_project_ids)
        .values_list("pk", flat=True)
    )
    if not affected:
        return
    # Serialize removals that affect the same team until the deletion commits.
    if connections[using or "default"].in_atomic_block:
        affected = set(
            Group.objects.using(using)
            .filter(pk__in=affected)
            .order_by("pk")
            .select_for_update()
            .values_list("pk", flat=True)
        )
    remaining = set(
        Group.components.through.objects.using(using)
        .filter(group_id__in=affected)
        .exclude(component_id__in=component_ids)
        .values_list("group_id", flat=True)
    )
    if affected - remaining:
        raise ValidationError(
            gettext(
                "Remove the component from its teams before deleting it. "
                "Deleting the last assigned component would expand the team's access."
            )
        )


def _deletion_origin_ids(origin: models.Model | models.QuerySet) -> set[int]:
    if isinstance(origin, models.QuerySet):
        return set(origin.values_list("pk", flat=True))
    return {origin.pk}


def _linked_deletion_ids(component_ids: set[int], using: str) -> set[int]:
    frontier = component_ids.copy()
    while frontier:
        frontier = (
            set(
                Component.objects.using(using)
                .filter(linked_component_id__in=frontier)
                .values_list("pk", flat=True)
            )
            - component_ids
        )
        component_ids.update(frontier)
    return component_ids


def _first_deleted_instance(
    instance: models.Model, origin: models.Model | models.QuerySet
) -> bool:
    if isinstance(origin, models.QuerySet):
        return instance.pk == origin.order_by("pk").values_list("pk", flat=True).first()
    return instance.pk == origin.pk


@receiver(pre_delete, sender=Component)
def prevent_component_team_scope_escalation(
    sender: type[Component],
    instance: Component,
    using: str,
    origin: models.Model | models.QuerySet | None = None,
    **kwargs: object,
) -> None:
    """Check direct component deletions once, including linked descendants."""
    if origin is None:
        component_ids = {instance.pk}
    elif isinstance(origin, Component) or (
        isinstance(origin, models.QuerySet) and origin.model is Component
    ):
        if not _first_deleted_instance(instance, origin):
            return
        component_ids = _deletion_origin_ids(origin)
    else:
        return
    validate_component_deletion(_linked_deletion_ids(component_ids, using), using=using)


@receiver(pre_delete, sender=Category)
def prevent_category_team_scope_escalation(
    sender: type[Category],
    instance: Category,
    using: str,
    origin: models.Model | models.QuerySet | None = None,
    **kwargs: object,
) -> None:
    """Check direct category deletions once, including child categories."""
    if not isinstance(origin, Category) and not (
        isinstance(origin, models.QuerySet) and origin.model is Category
    ):
        return
    if not _first_deleted_instance(instance, origin):
        return
    category_ids = _deletion_origin_ids(origin)
    frontier = category_ids.copy()
    while frontier:
        frontier = (
            set(
                Category.objects.using(using)
                .filter(category_id__in=frontier)
                .values_list("pk", flat=True)
            )
            - category_ids
        )
        category_ids.update(frontier)
    component_ids = set(
        Component.objects.using(using)
        .filter(category_id__in=category_ids)
        .values_list("pk", flat=True)
    )
    validate_component_deletion(_linked_deletion_ids(component_ids, using), using=using)


@receiver(pre_delete, sender=Project)
def prevent_project_team_scope_escalation(
    sender: type[Project],
    instance: Project,
    using: str,
    origin: models.Model | models.QuerySet | None = None,
    **kwargs: object,
) -> None:
    """Check a project deletion once before the collector removes its components."""
    if not isinstance(origin, Project) and not (
        isinstance(origin, models.QuerySet) and origin.model is Project
    ):
        return
    if not _first_deleted_instance(instance, origin):
        return
    project_ids = _deletion_origin_ids(origin)
    component_ids = set(
        Component.objects.using(using)
        .filter(project_id__in=project_ids)
        .values_list("pk", flat=True)
    )
    validate_component_deletion(
        _linked_deletion_ids(component_ids, using),
        using=using,
        deleting_project_ids=project_ids,
    )


@receiver(pre_delete, sender=ComponentList)
def prevent_component_list_team_scope_escalation(
    sender: type[ComponentList],
    instance: ComponentList,
    using: str,
    origin: ComponentList | models.QuerySet[ComponentList] | None = None,
    **kwargs: object,
) -> None:
    """Reject deletions that would leave a team without an assigned list."""
    if origin is not None and not _first_deleted_instance(instance, origin):
        return
    list_ids = {instance.pk} if origin is None else _deletion_origin_ids(origin)
    assignments = Group.componentlists.through.objects.using(using)
    assigned_teams = assignments.filter(componentlist_id__in=list_ids).values(
        "group_id"
    )
    affected = Group.objects.using(using).filter(pk__in=assigned_teams)

    # Concurrent deletions of different lists must check the same team in turn.
    locked_ids = list(
        affected.order_by("pk")
        .select_for_update(no_key=True)
        .values_list("pk", flat=True)
    )
    remaining_teams = assignments.exclude(componentlist_id__in=list_ids).values(
        "group_id"
    )
    if affected.filter(pk__in=locked_ids).exclude(pk__in=remaining_teams).exists():
        raise ValidationError(
            gettext(
                "Remove the component list from its teams before deleting it. "
                "Deleting the last assigned component list could expand a team's access."
            )
        )


@receiver(pre_delete, sender=Language)
def prevent_language_limit_scope_escalation(
    sender: type[Language],
    instance: Language,
    using: str,
    origin: Language | models.QuerySet[Language] | None = None,
    **kwargs: object,
) -> None:
    """Reject deletions that would leave a member language limit empty."""
    if origin is not None and not _first_deleted_instance(instance, origin):
        return
    language_ids = {instance.pk} if origin is None else _deletion_origin_ids(origin)
    # An empty limit means no limit, so removing its last language lifts it.
    for model, owner in (
        (TeamMembership, "teammembership_id"),
        (Invitation, "invitation_id"),
    ):
        limits = model.limit_languages.through.objects.using(using)
        limited = limits.filter(language_id__in=language_ids).values(owner)
        affected = model.objects.using(using).filter(pk__in=limited)

        # Concurrent deletions of different languages must check the same limit in turn.
        locked_ids = list(
            affected.order_by("pk")
            .select_for_update(no_key=True)
            .values_list("pk", flat=True)
        )
        remaining = limits.exclude(language_id__in=language_ids).values(owner)
        if affected.filter(pk__in=locked_ids).exclude(pk__in=remaining).exists():
            raise ValidationError(
                gettext(
                    "Remove the language from team member and invitation language "
                    "limits before deleting it. Deleting the last language of a limit "
                    "would expand the member's access."
                )
            )


def _add_component_permissions(
    membership: CachedPermissionMembership,
    values: set[tuple[int, int]],
    languages: PermissionLanguageScope | None,
    projects: PermissionCacheType,
    components: SimplePermissionCacheType,
    blocked_project_ids: set[int],
) -> None:
    for component_id, project_id in values:
        if not membership.allows_project(project_id):
            continue
        # A project block also revokes component and component list grants
        if project_id in blocked_project_ids:
            continue
        components[component_id].append((membership.permission_codenames, languages))
        projects[project_id].append((set(), languages))


class GroupQuerySet(models.QuerySet["Group", "Group"]):
    def order(self):
        """Ordering in project scope by priority."""
        return self.order_by(
            "defining_project__name", "defining_workspace__name", "name"
        )


class Group(models.Model):
    name = models.CharField(gettext_lazy("Name"), max_length=150)
    roles = models.ManyToManyField(
        Role,
        verbose_name=gettext_lazy("Roles"),
        blank=True,
        help_text=gettext_lazy("Choose roles granted to this team."),
    )

    defining_project = models.ForeignKey(
        "trans.Project",
        related_name="defined_groups",
        on_delete=models.deletion.CASCADE,
        null=True,
        blank=True,
    )
    defining_workspace = models.ForeignKey(
        "workspaces.Workspace",
        related_name="defined_groups",
        on_delete=models.deletion.CASCADE,
        null=True,
        blank=True,
    )

    project_selection = models.IntegerField(
        verbose_name=gettext_lazy("Project selection"),
        choices=(
            (SELECTION_MANUAL, gettext_lazy("As defined")),
            (SELECTION_ALL, gettext_lazy("All projects")),
            (SELECTION_ALL_PUBLIC, gettext_lazy("All public projects")),
            (SELECTION_ALL_PROTECTED, gettext_lazy("All protected projects")),
            (SELECTION_COMPONENT_LIST, gettext_lazy("From component list")),
        ),
        default=SELECTION_MANUAL,
    )
    projects = models.ManyToManyField(
        "trans.Project", verbose_name=gettext_lazy("Projects"), blank=True
    )
    components = models.ManyToManyField(
        "trans.Component",
        verbose_name=gettext_lazy("Components"),
        blank=True,
        help_text=gettext_lazy(
            "Empty selection grants access to all components in project scope."
        ),
    )
    componentlists = models.ManyToManyField(
        "trans.ComponentList",
        verbose_name=gettext_lazy("Component lists"),
        blank=True,
    )

    language_selection = models.IntegerField(
        verbose_name=gettext_lazy("Language selection"),
        choices=(
            (SELECTION_MANUAL, gettext_lazy("As defined")),
            (SELECTION_ALL, gettext_lazy("All languages")),
        ),
        default=SELECTION_MANUAL,
    )
    languages = models.ManyToManyField(
        "lang.Language", verbose_name=gettext_lazy("Languages"), blank=True
    )

    internal = models.BooleanField(
        verbose_name=gettext_lazy("Internal Weblate team"), default=False
    )

    admins = models.ManyToManyField(
        "weblate_auth.User",
        verbose_name=gettext_lazy("Team administrators"),
        blank=True,
        help_text=gettext_lazy(
            "The administrator can add or remove users from a team."
        ),
        related_name="administered_group_set",
    )
    enforced_2fa = models.BooleanField(
        verbose_name=gettext_lazy("Enforced two-factor authentication"),
        default=False,
        help_text=gettext_lazy(
            "Requires users to have two-factor authentication configured."
        ),
    )

    team_audit_before: dict[str, Any] | None = None

    objects = GroupQuerySet.as_manager()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Group"
        verbose_name_plural = "Groups"
        # ruff: ignore[mutable-class-default]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(defining_project__isnull=True)
                    | Q(defining_workspace__isnull=True)
                ),
                name="weblate_auth_group_single_definition",
            ),
            UniqueConstraint(
                fields=("defining_workspace", "name"),
                condition=Q(defining_workspace__isnull=False),
                name="weblate_auth_group_unique_workspace_name",
            ),
        ]

    def __str__(self) -> str:
        if self.defining_project_id is not None:
            return pgettext("Per-project access-control team name", self.name)
        if self.defining_workspace_id is not None:
            return pgettext("Per-workspace access-control team name", self.name)
        return pgettext("Access-control team name", self.name)

    def save(self, *args, **kwargs) -> None:
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            if self.defining_project_id:
                # Serialize name checks and writes, including built-in setup.
                Project.objects.using(using).select_for_update(no_key=True).only(
                    "pk"
                ).get(pk=self.defining_project_id)
            self.clean()
            if self.defining_workspace_id:
                self.language_selection = SELECTION_ALL
                if update_fields := kwargs.get("update_fields"):
                    kwargs["update_fields"] = {*update_fields, "language_selection"}
            super().save(*args, **kwargs)
            if self.defining_workspace_id:
                self.projects.clear()
                self.components.clear()
                self.componentlists.clear()
                self.languages.clear()
                return
            if self.project_selection != SELECTION_COMPONENT_LIST:
                self.componentlists.clear()
            if self.project_selection in {
                SELECTION_ALL,
                SELECTION_ALL_PUBLIC,
                SELECTION_ALL_PROTECTED,
            }:
                self.projects.clear()
            elif self.project_selection == SELECTION_COMPONENT_LIST:
                self.projects.set(
                    Project.objects.filter(
                        component__componentlist__in=self.componentlists.all()
                    ),
                    clear=True,
                )

    def get_absolute_url(self) -> str:
        return reverse("team", kwargs={"pk": self.pk})

    def clean(self) -> None:
        super().clean()
        if self.defining_project_id and self.defining_workspace_id:
            raise ValidationError(
                gettext("Team can be scoped either to a project or to a workspace.")
            )
        if (
            self.defining_project_id
            # Existing duplicate names remain editable until repaired. Check
            # uniqueness only when creating a team or changing its name/scope.
            and not Group.objects.filter(
                pk=self.pk,
                defining_project_id=self.defining_project_id,
                name=self.name,
            ).exists()
            and Group.objects.filter(
                defining_project_id=self.defining_project_id, name=self.name
            )
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {
                    "name": gettext(
                        "A team with this name already exists in this project."
                    )
                }
            )
        if (
            self.defining_workspace_id
            and Group.objects.filter(
                defining_workspace_id=self.defining_workspace_id, name=self.name
            )
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {
                    "name": gettext(
                        "A team with this name already exists in this workspace."
                    )
                }
            )

    def long_name(self, *, workspace_label: str | None = None) -> str:
        if self.defining_project:
            return f"{self.defining_project} / {self}"
        if workspace_label:
            return f"{workspace_label} / {self}"
        if self.defining_workspace is not None:
            return f"{self.defining_workspace.get_display_name()} / {self}"
        return str(self)


class TeamMembershipQuerySet(models.QuerySet["TeamMembership"]):
    def unlimited(self) -> Self:
        return self.filter(limit_languages__isnull=True)

    def unlimited_for_user(self, user: User) -> Self:
        queryset = self.filter(user=user, limit_languages__isnull=True)
        if user.is_bot or user.profile.has_2fa:
            return queryset
        return queryset.exclude(group__enforced_2fa=True)


@dataclass(frozen=True)
class MembershipLimitLanguageChange:
    previous_limit_languages: list[str]
    limit_languages: list[str]


class TeamMembership(models.Model):
    user = models.ForeignKey(
        "weblate_auth.User",
        on_delete=models.deletion.CASCADE,
        related_name="team_memberships",
    )
    group = models.ForeignKey(
        Group,
        on_delete=models.deletion.CASCADE,
        related_name="memberships",
    )
    limit_languages = models.ManyToManyField(
        "lang.Language",
        verbose_name=gettext_lazy("Limit languages"),
        blank=True,
        help_text=gettext_lazy(
            "Limit permissions from this team to these languages. "
            "Project-wide, component-wide and global permissions from this team "
            "are not granted when a language limit is set. "
            "Empty selection uses the team language selection without additional limit."
        ),
    )

    objects = TeamMembershipQuerySet.as_manager()

    class Meta:
        required_db_vendor = "postgresql"
        db_table = "weblate_auth_user_groups"
        # ruff: ignore[mutable-class-default]
        constraints = [
            UniqueConstraint(
                fields=("user", "group"),
                name="weblate_auth_user_groups_user_id_group_id_16cfc05b_uniq",
            )
        ]
        verbose_name = "Team membership"
        verbose_name_plural = "Team memberships"

    def __str__(self) -> str:
        return f"{self.user} / {self.group}"

    def get_limit_language_ids(self) -> set[int]:
        return {language.id for language in self.limit_languages.all()}

    @transaction.atomic
    def set_limit_languages(
        self,
        limit_languages: Iterable[Language],
        request: AuthenticatedHttpRequest | None = None,
        *,
        actor: User | None = None,
        audit: bool = True,
    ) -> MembershipLimitLanguageChange | None:
        TeamMembership.objects.select_for_update().filter(pk=self.pk).exists()
        limit_languages = list(limit_languages)
        limit_language_ids = {language.id for language in limit_languages}
        previous_limit_languages_by_id = dict(
            self.limit_languages.order_by("code").values_list("id", "code")
        )
        previous_limit_language_ids = set(previous_limit_languages_by_id)
        if previous_limit_language_ids == limit_language_ids:
            return None

        change = MembershipLimitLanguageChange(
            previous_limit_languages=list(previous_limit_languages_by_id.values()),
            limit_languages=sorted(language.code for language in limit_languages),
        )
        self.limit_languages.set(limit_languages)
        if audit:
            self.user.audit_team_access_change(
                request,
                self.group,
                actor=actor,
                previous_limit_languages=change.previous_limit_languages,
                limit_languages=change.limit_languages,
            )
        else:
            from weblate.accounts.models import TeamAuditLog  # ruff: ignore[import-outside-top-level]
            from weblate.auth.audit import audit_actor, record_team_event  # ruff: ignore[import-outside-top-level]

            initiating_user = audit_actor(request, actor)
            if initiating_user is not None:
                record_team_event(
                    self.group,
                    initiating_user,
                    TeamAuditLog.Event.MEMBER_CHANGED,
                    {
                        "username": self.user.username,
                        "previous_limit_languages": change.previous_limit_languages,
                        "limit_languages": change.limit_languages,
                    },
                )
        return change


bot_cache = ContextVar("bot_cache", default=dict)
BOT_NOREPLY_EMAIL_SUFFIX = "@bots.noreply.weblate.org"
PROJECT_BOT_USERNAME_PREFIX = "bot-"
SITE_BOT_USERNAME_PREFIX = "sitebot-"

validate_internal_bot_email = DjangoEmailValidator()


def kind_for_account(*, username: str, email: str | None, is_bot: bool) -> int:
    """Classify an account using the same heuristics as the kind backfill."""
    if username == settings.ANONYMOUS_USER_NAME:
        return ANONYMOUS_USER
    email_lower = (email or "").lower()
    if is_bot and email_lower.endswith(BOT_NOREPLY_EMAIL_SUFFIX.lower()):
        username_lower = username.lower()
        if username_lower.startswith(PROJECT_BOT_USERNAME_PREFIX):
            return PROJECT_BOT
        if username_lower.startswith(SITE_BOT_USERNAME_PREFIX):
            return SITE_BOT
    if is_bot and ":" in username:
        return INTERNAL_BOT
    return REGULAR_USER


def format_internal_bot_email(scope: str, name: str) -> str:
    """Generate and validate internal bot e-mail address."""
    username = f"{scope}:{name}"
    email = settings.INTERNAL_BOT_EMAIL_TEMPLATE.format(
        scope=scope,
        name=name,
        username=username,
        site_domain=settings.SITE_DOMAIN.rsplit(":", 1)[0],
        site_title=settings.SITE_TITLE,
    )
    if len(email) > EMAIL_LENGTH:
        raise ValidationError(
            gettext("Internal bot e-mail address is too long: %s") % email
        )
    validate_internal_bot_email(email)
    return email


def sync_internal_bot_emails(sender, **kwargs) -> None:
    """Update internal bot e-mails to match configured template."""
    using = kwargs.get("using")
    if using is not None and not router.allow_migrate_model(using, User):
        return

    queryset = User.objects.filter(is_bot=True, kind=INTERNAL_BOT).order_by("pk")
    if using is not None:
        queryset = queryset.using(using)

    updated = False
    for user in queryset.iterator():
        if user.username.count(":") != 1:
            continue
        scope, name = user.username.split(":")
        email = format_internal_bot_email(scope, name)
        if user.email == email:
            continue
        user.email = email
        user.save(using=using, update_fields=["email"])
        updated = True

    if updated:
        bot_cache.get({}).clear()


class UserManager(BaseUserManager["User"]):
    def _create_user(self, username, email, password, **extra_fields):
        """Create and save a User with the given fields."""
        if not username:
            msg = "The given username must be set"
            raise ValueError(msg)
        email = self.normalize_email(email)
        username = self.model.normalize_username(username)
        user = self.model(username=username, email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(username, email, password, **extra_fields)

    def create_superuser(self, username, email, password, **extra_fields):
        extra_fields.setdefault("is_superuser", True)

        if extra_fields.get("is_superuser") is not True:
            msg = "Superuser must have is_superuser=True."
            raise ValueError(msg)

        return self._create_user(username, email, password, **extra_fields)

    def get_or_create_bot(self, *, scope: str, name: str, verbose: str) -> User:
        cached = cast("dict[str, User]", bot_cache.get({}))
        username = f"{scope}:{name}"
        try:
            return cached[username]
        except KeyError:
            user = self.get_or_create(
                username=username,
                defaults={
                    "is_bot": True,
                    "full_name": verbose,
                    "email": format_internal_bot_email(scope, name),
                    "is_active": False,
                    "password": make_password(None),
                    "kind": INTERNAL_BOT,
                },
            )[0]
            cached[username] = user
            return user


class UserQuerySet(models.QuerySet["User", "User"]):
    def having_perm(self, perm: str, project: Project) -> Self:
        """
        All users having explicit permission on a project.

        Note: This intentionally does not list superusers or site-wide permissions
        given using project_selection.
        """
        active_blocks = UserBlock.objects.filter(
            user_id=OuterRef("pk"), project=project
        ).filter(Q(expiry__isnull=True) | Q(expiry__gt=timezone.now()))
        return (
            self.filter(
                team_memberships__in=TeamMembership.objects.unlimited()
                .filter(
                    group__roles__permissions__codename=perm,
                    group__projects=project,
                    group__components__isnull=True,
                    group__componentlists__isnull=True,
                    group__defining_workspace__isnull=True,
                )
                .filter(
                    Q(group__defining_project__isnull=True)
                    | Q(group__defining_project=project)
                )
                .exclude(group__project_selection=SELECTION_COMPONENT_LIST)
            )
            .filter(Q(is_superuser=True) | ~Exists(active_blocks))
            .distinct()
        )

    def all_admins(self, project: Project) -> Self:
        """All admins in a project."""
        return self.having_perm("project.edit", project)

    def all_reviewers(self, project: Project) -> UserQuerySet:
        """All reviewers in a project."""
        return self.having_perm("unit.review", project)

    def order(self):
        return self.order_by("username")

    def filter_search_access(self, user: User) -> Self:
        """Hide bot accounts from unprivileged user listings and searches."""
        if user.has_perm("user.view") or user.has_perm("user.edit"):
            return self
        # Deleted bots keep is_bot=True after kind is reset to regular.
        return self.filter(
            (Q(kind=REGULAR_USER) & (Q(is_bot=False) | Q(is_active=True)))
            | Q(pk=user.pk)
        )

    def search(
        self,
        query: str,
        parser: Literal["plain", "user", "superuser"] = "user",
        **context,
    ):
        """High level wrapper for searching."""
        if parser == "plain":
            result = self.filter(
                Q(username__icontains=query) | Q(full_name__icontains=query)
            )
        else:
            filters, annotations = parse_query(query, parser=parser, **context)
            result = self.annotate(**annotations).filter(filters)
        return result.distinct()

    def get_author_by_email(
        self,
        author_name: str | None,
        author_email: str | None,
        fallback: User | None,
        request: AuthenticatedHttpRequest,
    ) -> User | None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.models import AuditLog

        if author_email and (fallback is None or not fallback.has_email(author_email)):
            try:
                validate_username(author_email)
            except ValidationError:
                # Valid e-mail addresses can contain characters forbidden in URLs.
                username = f"import-author-{uuid.uuid4().hex}"
            else:
                username = (
                    author_email
                    if len(author_email) <= USERNAME_LENGTH
                    else f"import-author-{uuid.uuid4().hex}"
                )
            defaults = {
                "username": username,
                "full_name": author_name or author_email,
            }
            try:
                author, created = User.objects.get_or_create(
                    email=author_email, defaults=defaults
                )
            except IntegrityError:
                # Another account may already use this e-mail as its username.
                if username != author_email:
                    raise
                defaults["username"] = f"import-author-{uuid.uuid4().hex}"
                author, created = User.objects.get_or_create(
                    email=author_email, defaults=defaults
                )
            if created:
                AuditLog.objects.create(author, request, "autocreated")
            if fallback is None and author.is_anonymous:
                return author
            if author.is_active and not author.is_bot and not author.is_anonymous:
                return author
        return fallback

    def get_or_create(
        self,
        defaults: Mapping[str, Any] | None = None,
        # ruff: ignore[any-type]
        **kwargs: Any,
    ) -> tuple[User, bool]:
        filtered: dict[str, Any] | None
        extra: dict[str, Any]
        if defaults is None:
            filtered = None
            extra = {}
        else:
            filtered = {
                name: value
                for name, value in defaults.items()
                if name not in User.DUMMY_FIELDS
            }
            extra = {
                name: value
                for name, value in defaults.items()
                if name in User.DUMMY_FIELDS
            }

        user, created = super().get_or_create(defaults=filtered, **kwargs)
        if created:
            user.extra_data = extra
            user.save()
        return user, created


@functools_cache
def _get_anonymous() -> User:
    """Return cached anonymous user prototype."""
    return User.objects.select_related("profile").get(
        username=settings.ANONYMOUS_USER_NAME
    )


def get_anonymous() -> User:
    """Return an anonymous user instance."""
    user = copy(_get_anonymous())
    fields_cache = user._state.fields_cache  # ruff: ignore[private-member-access]
    if profile := fields_cache.get("profile"):
        # Keep cached Profile properties local to this anonymous user copy.
        profile = copy(profile)
        profile.user = user
        fields_cache["profile"] = profile
    user.clear_permissions_cache()
    return user


get_anonymous.cache_clear = _get_anonymous.cache_clear  # type: ignore[attr-defined]


def convert_groups(objs):
    """Convert Django Group objects to Weblate ones."""
    objs = list(objs)
    for idx, obj in enumerate(objs):
        if isinstance(obj, DjangoGroup):
            objs[idx] = Group.objects.get_or_create(name=obj.name)[0]
    return objs


def wrap_group(func):
    """Replace Django Group instances by Weblate Group instances."""

    def group_wrapper(self, *objs, **kwargs):
        objs = convert_groups(objs)
        return func(self, *objs, **kwargs)

    return group_wrapper


def wrap_group_list(func):
    """Replace Django Group instances by Weblate Group instances."""

    def group_list_wrapper(self, objs, **kwargs):
        objs = convert_groups(objs)
        return func(self, objs, **kwargs)

    return group_list_wrapper


class GroupManyToManyField(models.ManyToManyField):
    """Customized field to accept Django Groups objects as well."""

    def contribute_to_class(
        self, cls: type[models.Model], name: str, private_only: bool = False, **kwargs
    ) -> None:
        super().contribute_to_class(cls, name, private_only=private_only, **kwargs)

        # Get related descriptor
        descriptor = getattr(cls, self.name)

        # We care only on forward relation
        if not descriptor.reverse:
            # We are running in a migration
            if isinstance(descriptor.rel.model, str):
                return

            # Get related manager class
            related_manager_cls = descriptor.related_manager_cls

            # Monkey patch it to accept Django Group instances as well
            related_manager_cls.add = wrap_group(related_manager_cls.add)
            related_manager_cls.remove = wrap_group(related_manager_cls.remove)
            related_manager_cls.set = wrap_group_list(related_manager_cls.set)


class User(AbstractBaseUser):
    session_generation = models.PositiveBigIntegerField(default=0, editable=False)

    contributor_visibility: dict[tuple[object, ...], bool]

    @dataclass
    class AuditState:
        group_ids: set[int]
        is_superuser: bool
        is_active: bool
        has_expiry: bool
        identity: dict[str, str | None]

    username = UsernameField(
        gettext_lazy("Username"),
        max_length=USERNAME_LENGTH,
        unique=True,
        help_text=gettext_lazy(
            "Username may only contain letters, "
            "numbers or the following characters: @ . + - _"
        ),
        validators=[validate_username],
        error_messages={
            "unique": gettext_lazy("A user with that username already exists.")
        },
    )
    full_name = models.CharField(
        gettext_lazy("Full name"),
        max_length=FULLNAME_LENGTH,
        blank=False,
        validators=[validate_fullname],
    )
    email = EmailField(
        gettext_lazy("E-mail"),
        blank=False,
        null=True,
        unique=True,
    )
    is_superuser = models.BooleanField(
        gettext_lazy("Superuser status"),
        default=False,
        help_text=gettext_lazy("User has all possible permissions."),
    )
    is_active = models.BooleanField(
        gettext_lazy("Active"),
        default=True,
        help_text=gettext_lazy("Mark user as inactive instead of removing."),
    )
    is_bot = models.BooleanField(
        "Robot user",
        default=False,
        db_index=True,
    )
    date_expires = models.DateTimeField(
        gettext_lazy("Expires"),
        null=True,
        blank=True,
        default=None,
        validators=[MinValueValidator(timezone.now)],
        help_text=gettext_lazy("The account will be disabled after the expiry."),
    )
    date_joined = models.DateTimeField(
        gettext_lazy("Date joined"), default=timezone.now
    )
    groups = GroupManyToManyField(
        Group,
        verbose_name=gettext_lazy("Teams"),
        blank=True,
        through=TeamMembership,
        help_text=gettext_lazy(
            "The user is granted all permissions included in membership of these teams."
        ),
    )
    kind = models.IntegerField(
        gettext_lazy("Account kind"),
        default=REGULAR_USER,
        choices=(
            (REGULAR_USER, gettext_lazy("Regular user")),
            (ANONYMOUS_USER, gettext_lazy("Anonymous user")),
            (INTERNAL_BOT, gettext_lazy("Internal bot")),
            (PROJECT_BOT, gettext_lazy("Project bot")),
            (SITE_BOT, gettext_lazy("Site bot")),
        ),
        help_text=gettext_lazy(
            "Whether this is a regular account, the anonymous user, "
            "or a Weblate-managed bot."
        ),
    )

    objects = UserManager.from_queryset(UserQuerySet)()
    _audit_state: AuditState | None = None

    # django_otp integration (via OTPMiddleware)
    otp_device: Device

    EMAIL_FIELD = "email"
    USERNAME_FIELD = "username"
    # ruff: ignore[mutable-class-default]
    REQUIRED_FIELDS = ["email", "full_name"]
    DUMMY_FIELDS = ("first_name", "last_name", "is_staff")

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "User"
        verbose_name_plural = "Users"
        # ruff: ignore[mutable-class-default]
        constraints = [
            UniqueConstraint(Upper("username"), name="weblate_auth_user_username_ci"),
            UniqueConstraint(
                email_key_expression("email"), name="weblate_auth_user_email_ci"
            ),
        ]
        # ruff: ignore[mutable-class-default]
        indexes = [
            models.Index(fields=["kind"], name="weblate_auth_user_kind_idx"),
        ]

    def __str__(self) -> str:
        return self.full_name

    def save(self, *args, **kwargs) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.models import AccountActivity, AuditLog

        original = None
        if self.pk:
            original = User.objects.get(pk=self.pk)
            # Only explicit revocation advances this field. Even a full save
            # from an older request must leave the database value untouched.
            fields = kwargs.get("update_fields")
            if fields is None:
                deferred = self.get_deferred_fields()
                fields = {
                    field.attname
                    for field in self._meta.concrete_fields
                    if not field.primary_key and field.attname not in deferred
                }
            kwargs["update_fields"] = set(fields) - {"session_generation"}
        if self.is_anonymous:
            self.is_active = False
        # Generate full name from parts
        # This is needed with LDAP authentication when the
        # server does not contain full name
        if "first_name" in self.extra_data and "last_name" in self.extra_data:
            self.full_name = (
                f"{self.extra_data['first_name']} {self.extra_data['last_name']}"
            )
        elif "first_name" in self.extra_data:
            self.full_name = self.extra_data["first_name"]
        elif "last_name" in self.extra_data:
            self.full_name = self.extra_data["last_name"]
        if not self.email:
            self.email = None
        if not self.is_active:
            self.date_expires = None
        update_fields = kwargs.get("update_fields")
        password_changed = (
            original is not None
            and (update_fields is None or "password" in update_fields)
            and original.password != self.password
        )
        email_changed = (
            original is not None
            and original.email != self.email
            and (update_fields is None or "email" in update_fields)
            and not self.is_bot
            and not self.is_anonymous
            and (self.is_active or self.full_name != "Deleted User")
        )
        if password_changed or email_changed:
            # ruff: ignore[import-outside-top-level]
            from weblate.accounts.inactivity import account_expiry_days
            from weblate.accounts.sessions import clear_password_sessions  # ruff: ignore[import-outside-top-level]

            using = kwargs.get("using") or router.db_for_write(
                type(self), instance=self
            )
            with transaction.atomic(using=using):
                super().save(*args, **kwargs)
                if password_changed:
                    clear_password_sessions(self, using)
                if email_changed:
                    activity_fields = {
                        "last_activity": timezone.now(),
                        **AccountActivity.cleared_schedule(),
                    }
                    activity_states = AccountActivity.objects.using(using)
                    if account_expiry_days():
                        activity_states.update_or_create(
                            user_id=self.pk, defaults=activity_fields
                        )
                    else:
                        activity_states.filter(
                            user_id=self.pk, removal_at__isnull=False
                        ).update(**activity_fields)
        else:
            super().save(*args, **kwargs)
        self.clear_permissions_cache()
        if (
            original
            and original.is_active != self.is_active
            and (update_fields is None or "is_active" in update_fields)
            and self.full_name != "Deleted User"
            and not self.is_anonymous
            and self._audit_state is None
        ):
            activity: str
            if original.date_expires and not self.is_active:
                activity = "disabled-expiry"
            elif self.is_active:
                activity = "enabled"
            else:
                activity = "disabled"
            AuditLog.objects.create(user=self, request=None, activity=activity)

    def get_absolute_url(self) -> str:
        return reverse("user_page", kwargs={"user": self.username})

    def __init__(self, *args, **kwargs) -> None:
        self.extra_data: dict[str, str] = {}
        self.cla_cache: ClaCache = {}
        self.current_subscription: Subscription | None = None
        for name in self.DUMMY_FIELDS:
            if name in kwargs:
                self.extra_data[name] = kwargs.pop(name)
        super().__init__(*args, **kwargs)

    def clear_permissions_cache(self) -> None:
        """Clear cached permission and access-scope data on this user instance."""
        self.cla_cache = {}
        perm_caches = (
            "_permissions",
            "contributor_visibility",
            "allowed_projects",
            "needs_component_restrictions_filter",
            "needs_project_filter",
            "watched_projects",
            "owned_projects",
            "managed_projects",
            "accessible_managed_projects",
            "visible_repository_conflict_ids",
            "global_permissions",
            "cached_memberships",
        )
        for name in perm_caches:
            if name in self.__dict__:
                del self.__dict__[name]

    def _get_session_auth_hash(self, secret: str | None = None) -> str:
        # Django also calls this for each SECRET_KEY_FALLBACKS entry.
        password_hash = super()._get_session_auth_hash(secret)  # type: ignore[misc]
        if not self.session_generation:
            return password_hash
        return salted_hmac(
            "weblate.auth.User.session_generation",
            f"{self.session_generation}:{password_hash}",
            secret=secret,
            algorithm="sha256",
        ).hexdigest()

    def has_usable_password(self):
        # For some reason Django says that empty string is a valid password
        return self.password and super().has_usable_password()

    def check_password(self, raw_password: str | None) -> bool:
        """Keep leaked-password findings valid when Django upgrades a hash."""
        old_password = self.password
        correct, must_update = verify_password(raw_password, old_password)
        if not correct or not must_update:
            return correct

        from weblate.wladmin.security import (  # ruff: ignore[import-outside-top-level]
            upgrade_password_finding_fingerprints,
        )

        database = router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=database):
            current_password = (
                type(self)
                .objects.using(database)
                .select_for_update()
                .values_list("password", flat=True)
                .get(pk=self.pk)
            )
            if current_password != old_password:
                # A reset or another login won the race. Verify the current hash
                # rather than restoring a stale password over that change.
                self.password = current_password
                return self.check_password(raw_password)
            self.set_password(raw_password)
            # Match Django: a hash upgrade is not a password change.
            self._password = None
            self.save(using=database, update_fields=["password"])
            upgrade_password_finding_fingerprints(self, old_password, using=database)
        return True

    async def acheck_password(self, raw_password: str | None) -> bool:
        return await sync_to_async(self.check_password, thread_sensitive=True)(
            raw_password
        )

    @cached_property
    def is_anonymous(self):
        return self.kind == ANONYMOUS_USER

    @cached_property
    def is_internal(self):
        return self.is_anonymous or self.kind == INTERNAL_BOT

    @property
    def is_site_api_token_bot(self) -> bool:
        return self.kind == SITE_BOT

    @property
    def is_project_api_token_bot(self) -> bool:
        return self.kind == PROJECT_BOT

    @property
    def is_anonymized(self) -> bool:
        if self.is_active or self.full_name != "Deleted User":
            return False
        deleted_username = f"deleted-{self.pk}"
        return self.username == deleted_username or self.username.startswith(
            f"{deleted_username}-"
        )

    def account_edit_blocked(self, actor: object) -> bool:
        """Protect internal and anonymized accounts and prevent bot self-edits."""
        return self.is_internal or self.is_anonymized or (self.is_bot and self == actor)

    @property
    def protected_account_fields(self) -> tuple[str, ...]:
        if self.is_site_api_token_bot or self.is_project_api_token_bot:
            return ("username", "email", "is_bot")
        return ()

    def is_verified(self) -> bool:
        # django_otp overrides this method in OTPMiddleware
        return False

    @cached_property
    def is_authenticated(self) -> bool:  # type: ignore[override]
        return not self.is_anonymous

    def get_full_name(self):
        return self.full_name

    def get_short_name(self):
        return self.full_name

    def __setattr__(self, name, value) -> None:
        """Mimic first/last name for third-party auth and ignore is_staff flag."""
        if name in self.DUMMY_FIELDS:
            self.extra_data[name] = value
        else:
            super().__setattr__(name, value)

    def has_module_perms(self, module):
        """Compatibility API for admin interface."""
        return self.is_superuser

    @property
    def is_staff(self):
        """Compatibility API for admin interface."""
        return self.is_superuser

    @property
    def first_name(self) -> str:
        """Compatibility API for third-party modules."""
        return ""

    @property
    def last_name(self):
        """Compatibility API for third-party modules."""
        return self.full_name

    def has_perms(
        self,
        perm_list: list[str],
        obj: models.Model | ProjectLanguage | CategoryLanguage | None = None,
    ) -> bool:
        return all(self.has_perm(perm, obj) for perm in perm_list)

    def has_perm(
        self,
        perm: str,
        obj: models.Model | ProjectLanguage | CategoryLanguage | None = None,
    ) -> PermissionResult | bool:
        """Permission check."""
        # Weblate global scope permissions
        if perm in GLOBAL_PERM_NAMES:
            return check_global_permission(self, perm)

        # Compatibility API for admin interface
        if is_django_permission(perm):
            return self.is_superuser

        # Validate perms
        if perm not in SPECIALS and perm not in PERMISSION_NAMES:
            msg = f"Invalid permission: {perm}"
            raise ValueError(msg)

        # Special permission functions
        if perm in SPECIALS:
            return SPECIALS[perm](self, perm, obj)

        # Generic permission
        return check_permission(self, perm, obj)

    async def aprepare_permissions(self) -> None:
        """Populate synchronous permission caches for async callers."""
        if self.is_superuser:
            return

        def prepare() -> None:
            _ = self._permissions
            _ = self.global_permissions
            _ = self.needs_project_filter
            _ = self.needs_component_restrictions_filter
            _ = self.accessible_managed_projects

        await sync_to_async(prepare, thread_sensitive=True)()

    def can_access_project(self, project):
        """Check access to given project."""
        if self.is_superuser:
            return True
        return bool(self.get_project_permissions(project))

    def get_project_permissions(self, project: Project) -> SimplePermissionList:
        # Build a fresh list as we need to merge them
        result: SimplePermissionList = []
        # This relies on project_permission being defaultdict(list)
        result.extend(self.project_permissions[project.pk])  # type: ignore[arg-type]
        # Apply blocking
        if result == [(None, None)]:
            return []
        if project.access_control == Project.ACCESS_PUBLIC:
            result.extend(
                self.project_permissions[-SELECTION_ALL_PUBLIC]  # type: ignore[arg-type]
            )
        elif project.access_control == Project.ACCESS_PROTECTED:
            result.extend(
                self.project_permissions[-SELECTION_ALL_PROTECTED]  # type: ignore[arg-type]
            )
        result.extend(
            self.project_permissions[-SELECTION_ALL]  # type: ignore[arg-type]
        )
        return result

    def check_access(self, project) -> None:
        """Raise an error if user is not allowed to access this project."""
        if not self.can_access_project(project):
            msg = "Access denied"
            raise Http404(msg)

    def can_access_component(self, component) -> bool:
        """Check access to given component."""
        if self.is_superuser:
            return True
        if not self.can_access_project(component.project):
            return False
        return (
            not component.restricted
            or component.pk in self.component_permissions
            or bool(self.has_perm("project.edit", component.project))
        )

    def get_component_access_query(self, path: str = "") -> Q:
        """Return the visibility filter for components at a relation path."""
        prefix = f"{path}__" if path else ""
        return (
            Q(**{f"{prefix}restricted": False})
            | Q(**{f"{prefix}pk__in": self.component_permissions})
            | Q(
                **{
                    f"{prefix}project_id__in": self.accessible_managed_projects.values(
                        "pk"
                    )
                }
            )
        )

    def check_access_component(self, component) -> None:
        """Raise an error if user is not allowed to access this component."""
        if not self.can_access_component(component):
            msg = "Access denied"
            raise Http404(msg)

    @cached_property
    def allowed_projects(self):
        """List of allowed projects."""
        if self.is_superuser:
            return Project.objects.order()
        return Project.objects.filter(self.get_project_access_query()).order()

    def get_project_access_query(
        self, prefix: str = "", *, permissions: PermissionCacheType | None = None
    ) -> Q:
        """Return direct project access filter for related objects."""
        if self.is_superuser:
            return Q()

        if permissions is None:
            permissions = self.project_permissions

        field_prefix = f"{prefix}__" if prefix else ""
        # All public and protected projects are accessible
        acls = {Project.ACCESS_PUBLIC, Project.ACCESS_PROTECTED}
        if permissions[-SELECTION_ALL]:
            acls.add(Project.ACCESS_PRIVATE)
            acls.add(Project.ACCESS_CUSTOM)
        condition = Q(**{f"{field_prefix}access_control__in": acls})

        blocked_ids = {
            key for key, grants in permissions.items() if grants == [(None, None)]
        }
        if blocked_ids:
            condition &= ~Q(**{f"{field_prefix}pk__in": blocked_ids})

        # Add project-specific allowance
        restricted = {-SELECTION_ALL_PUBLIC, -SELECTION_ALL_PROTECTED, -SELECTION_ALL}
        project_ids = {
            key
            for key, grants in permissions.items()
            if key not in restricted and key not in blocked_ids and grants
        }
        if project_ids:
            condition |= Q(**{f"{field_prefix}pk__in": project_ids})
        return condition

    @cached_property
    def needs_component_restrictions_filter(self):
        if self.is_superuser:
            return False
        return self.allowed_projects.filter(component__restricted=True).exists()

    @cached_property
    def needs_project_filter(self):
        if self.is_superuser:
            return False
        if any(
            key > 0 and permissions == [(None, None)]
            for key, permissions in self.project_permissions.items()
        ):
            return True
        if self.project_permissions[-SELECTION_ALL]:
            return False
        return Project.objects.exclude(
            pk__in=self.allowed_projects.values("pk").order_by()
        ).exists()

    @cached_property
    def watched_projects(self):
        """
        List of watched projects.

        Ensure ACL filtering applies (the user could have been removed
        from the project meanwhile)
        """
        return (self.profile.watched.all() & self.allowed_projects).order()

    @cached_property
    def owned_projects(self):
        return self.projects_with_perm("project.edit", explicit=True)

    @cached_property
    def managed_projects(self):
        return self.projects_with_perm("project.edit")

    @cached_property
    def accessible_managed_projects(self) -> ProjectQuerySet:
        """Projects where project administration also grants component access."""
        result = self.managed_projects.filter(pk__in=self.allowed_projects)
        if not self.is_superuser and not self.is_bot and not self.profile.has_2fa:
            result = result.filter(enforced_2fa=False)
        return result

    @cached_property
    def visible_repository_conflict_ids(self) -> set[int]:
        """Batch accessible peers referenced by current repository conflict alerts."""
        from weblate.trans.models import Alert  # ruff: ignore[import-outside-top-level]

        references = (
            Alert.objects.filter(name="ConflictingRepositorySetup")
            .annotate(
                peer_id=models.Func(
                    "details",
                    models.Value("$.component_ids[*]"),
                    function="jsonb_path_query",
                    output_field=models.JSONField(),
                )
            )
            .values("peer_id")
        )
        return set(
            Component.objects.filter_access(self)
            .alias(
                json_pk=models.Func(
                    F("pk"), function="to_jsonb", output_field=models.JSONField()
                )
            )
            .filter(json_pk__in=models.Subquery(references))
            .values_list("pk", flat=True)
        )

    def effective_administered_groups(self):
        """Suspend legacy conflicting grants until a manager resolves them."""
        limited = self.team_memberships.filter(limit_languages__isnull=False)
        return self.administered_group_set.exclude(pk__in=limited.values("group_id"))

    @cached_property
    def cached_memberships(self) -> list[CachedPermissionMembership]:
        limit_languages = TeamMembership.limit_languages.through
        group_componentlists = Group.componentlists.through
        group_components = Group.components.through
        group_projects = Group.projects.through

        membership_rows = list(
            self.team_memberships.annotate(
                has_limit_languages=models.Exists(
                    limit_languages.objects.filter(
                        teammembership_id=models.OuterRef("pk")
                    )
                ),
                has_componentlists=models.Exists(
                    group_componentlists.objects.filter(
                        group_id=models.OuterRef("group_id")
                    )
                ),
                has_components=models.Exists(
                    group_components.objects.filter(
                        group_id=models.OuterRef("group_id")
                    )
                ),
                has_projects=models.Exists(
                    group_projects.objects.filter(group_id=models.OuterRef("group_id"))
                ),
            )
            .values(
                "id",
                "group_id",
                "group__defining_project_id",
                "group__defining_workspace_id",
                "group__project_selection",
                "group__language_selection",
                "group__enforced_2fa",
                "has_limit_languages",
                "has_componentlists",
                "has_components",
                "has_projects",
            )
            .order_by("group_id")
        )
        if not membership_rows:
            return []

        group_ids = [row["group_id"] for row in membership_rows]
        limited_membership_ids = [
            row["id"] for row in membership_rows if row["has_limit_languages"]
        ]
        componentlist_group_ids = [
            row["group_id"] for row in membership_rows if row["has_componentlists"]
        ]
        component_group_ids = [
            row["group_id"] for row in membership_rows if row["has_components"]
        ]
        project_group_ids = [
            row["group_id"] for row in membership_rows if row["has_projects"]
        ]
        manual_language_group_ids = [
            row["group_id"]
            for row in membership_rows
            if row["group__language_selection"] != SELECTION_ALL
        ]

        limit_language_ids = _fetch_relation_ids(
            TeamMembership.limit_languages.through,
            "teammembership_id",
            "language_id",
            limited_membership_ids,
            using=self._state.db,
        )
        group_language_ids = _fetch_relation_ids(
            Group.languages.through,
            "group_id",
            "language_id",
            manual_language_group_ids,
            using=self._state.db,
        )
        group_role_ids = _fetch_relation_ids(
            Group.roles.through, "group_id", "role_id", group_ids, using=self._state.db
        )
        role_permissions = _fetch_role_permissions(
            (role_id for role_ids in group_role_ids.values() for role_id in role_ids),
            using=self._state.db,
        )
        group_permission_codenames: defaultdict[int, set[str]] = defaultdict(set)
        for group_id, role_ids in group_role_ids.items():
            for role_id in role_ids:
                group_permission_codenames[group_id].update(role_permissions[role_id])

        group_componentlist_ids = _fetch_relation_ids(
            Group.componentlists.through,
            "group_id",
            "componentlist_id",
            componentlist_group_ids,
            using=self._state.db,
        )
        componentlist_component_values = _fetch_component_values(
            ComponentList.components.through,
            "componentlist_id",
            (
                componentlist_id
                for componentlist_ids in group_componentlist_ids.values()
                for componentlist_id in componentlist_ids
            ),
            using=self._state.db,
        )
        group_component_values = _fetch_component_values(
            Group.components.through,
            "group_id",
            component_group_ids,
            using=self._state.db,
        )

        group_componentlist_component_values: defaultdict[int, set[tuple[int, int]]] = (
            defaultdict(set)
        )
        for group_id, componentlist_ids in group_componentlist_ids.items():
            for componentlist_id in componentlist_ids:
                group_componentlist_component_values[group_id].update(
                    componentlist_component_values[componentlist_id]
                )

        group_project_ids = _fetch_relation_ids(
            Group.projects.through,
            "group_id",
            "project_id",
            project_group_ids,
            using=self._state.db,
        )

        return [
            CachedPermissionMembership(
                defining_project_id=row["group__defining_project_id"],
                defining_workspace_id=row["group__defining_workspace_id"],
                project_selection=row["group__project_selection"],
                language_selection=row["group__language_selection"],
                enforced_2fa=row["group__enforced_2fa"],
                limit_language_ids=limit_language_ids[row["id"]],
                language_ids=group_language_ids[row["group_id"]],
                permission_codenames=group_permission_codenames[row["group_id"]],
                componentlist_component_values=group_componentlist_component_values[
                    row["group_id"]
                ],
                has_componentlists=bool(group_componentlist_ids[row["group_id"]]),
                has_components=row["has_components"],
                component_values=group_component_values[row["group_id"]],
                project_ids=group_project_ids[row["group_id"]],
            )
            for row in membership_rows
        ]

    def group_enforces_2fa(self) -> bool:
        return any(membership.enforced_2fa for membership in self.cached_memberships)

    @staticmethod
    def get_membership_languages(
        membership: CachedPermissionMembership,
    ) -> PermissionLanguageScope | None:
        if membership.language_selection == SELECTION_ALL:
            group_languages = None
        else:
            group_languages = membership.language_ids

        limit_languages = membership.limit_language_ids
        if not limit_languages:
            if group_languages is None:
                return None
            return PermissionLanguageScope(group_languages, membership_limited=False)
        if group_languages is None:
            languages = limit_languages
        else:
            languages = group_languages & limit_languages
        return PermissionLanguageScope(languages, membership_limited=True)

    @cached_property
    def _permissions(self) -> PermissionsDictType:
        """Fetch all user permissions into a dictionary."""
        return self._build_permissions()

    def _build_permissions(
        self, *, ignore_temporary_restrictions: bool = False
    ) -> PermissionsDictType:
        """Build entitlements, optionally retaining temporarily unavailable grants."""
        projects: PermissionCacheType = defaultdict(list)
        components: SimplePermissionCacheType = defaultdict(list)
        workspaces: dict[uuid.UUID, set[str]] = defaultdict(set)
        blocked_project_ids: set[int] = set()

        if not ignore_temporary_restrictions:
            now = timezone.now()
            for block in self.userblock_set.all():
                if block.expiry is not None and block.expiry <= now:
                    # Delete expired blocks
                    block.delete()
                else:
                    blocked_project_ids.add(block.project_id)

        with start_span(op="auth.permissions", name=self.username):
            for membership in self.cached_memberships:
                # Skip permissions for not verified users
                if (
                    not ignore_temporary_restrictions
                    and membership.enforced_2fa
                    and not self.profile.has_2fa
                ):
                    continue
                languages = self.get_membership_languages(membership)
                if (
                    languages is not None
                    and languages.membership_limited
                    and not languages.language_ids
                ):
                    continue
                permissions = membership.permission_codenames
                if membership.defining_workspace_id:
                    if languages is None or not languages.membership_limited:
                        workspaces[membership.defining_workspace_id].update(
                            permission
                            for permission in permissions
                            if permission in WORKSPACE_SCOPED_PERM_NAMES
                        )
                    continue

                # An empty list selection must not use stale derived project links.
                if (
                    membership.has_componentlists
                    or membership.project_selection == SELECTION_COMPONENT_LIST
                ):
                    _add_component_permissions(
                        membership,
                        membership.componentlist_component_values,
                        languages,
                        projects,
                        components,
                        blocked_project_ids,
                    )
                    continue

                # Component specific permissions
                if membership.has_components:
                    _add_component_permissions(
                        membership,
                        membership.component_values,
                        languages,
                        projects,
                        components,
                        blocked_project_ids,
                    )
                    continue

                # Handle project selection
                if membership.defining_project_id is not None:
                    if membership.defining_project_id in membership.project_ids:
                        projects[membership.defining_project_id].append(
                            (permissions, languages)
                        )
                elif membership.project_selection in {
                    SELECTION_ALL_PUBLIC,
                    SELECTION_ALL_PROTECTED,
                    SELECTION_ALL,
                }:
                    projects[-membership.project_selection].append(
                        (permissions, languages)
                    )
                else:
                    # Project specific permissions
                    for project_id in membership.project_ids:
                        projects[project_id].append((permissions, languages))
        # Apply blocking
        for project_id in blocked_project_ids:
            # Remove all permissions for blocked user
            projects[project_id] = [(None, None)]
        return {
            "projects": projects,
            "components": components,
            "workspaces": workspaces,
        }

    def get_subscription_retention_queries(self) -> tuple[Q, Q]:
        """
        Return project/component access ignoring blocks and two-factor gates.

        These entitlements only decide which subscriptions to retain. They must
        never authorize delivery or expose otherwise inaccessible objects.
        """
        if self.is_superuser:
            return Q(), Q()
        permissions = self._build_permissions(ignore_temporary_restrictions=True)
        projects = permissions["projects"]
        managed = Q(pk__in=())
        for project_id, grants in projects.items():
            if not any(
                perms is not None
                and "project.edit" in perms
                and (languages is None or not languages.membership_limited)
                for perms, languages in grants
            ):
                continue
            if project_id == -SELECTION_ALL:
                managed = Q()
                break
            if project_id == -SELECTION_ALL_PUBLIC:
                managed |= Q(access_control=Project.ACCESS_PUBLIC)
            elif project_id == -SELECTION_ALL_PROTECTED:
                managed |= Q(access_control=Project.ACCESS_PROTECTED)
            else:
                managed |= Q(pk=project_id)
        managed_projects = Project.objects.using(self._state.db).filter(managed)
        component_access = (
            Q(restricted=False)
            | Q(pk__in=permissions["components"])
            | Q(project__in=managed_projects)
        )
        return (
            self.get_project_access_query(permissions=projects),
            self.get_project_access_query("project", permissions=projects)
            & component_access,
        )

    @property
    def project_permissions(self) -> PermissionCacheType:
        """List all project permissions."""
        return self._permissions["projects"]

    @property
    def component_permissions(self) -> SimplePermissionCacheType:
        """List all component permissions."""
        return self._permissions["components"]

    @property
    def workspace_permissions(self) -> dict[uuid.UUID, set[str]]:
        """List all workspace permissions."""
        return self._permissions["workspaces"]

    @cached_property
    def global_permissions(self) -> set[str]:
        return set(
            Permission.objects.filter(
                role__group__in=self.unlimited_membership_group_ids,
                role__group__defining_project__isnull=True,
                role__group__defining_workspace__isnull=True,
                codename__in=GLOBAL_PERM_NAMES,
            ).values_list("codename", flat=True)
        )

    @property
    def unlimited_membership_group_ids(self):
        return TeamMembership.objects.unlimited_for_user(self).values_list(
            "group_id", flat=True
        )

    def projects_with_perm(self, perm: str, explicit: bool = False):
        if not explicit and self.is_superuser:
            return Project.objects.all().order()
        # Explicit project permissions, excluding component-scoped teams.
        condition = (
            Q(group__in=self.unlimited_membership_group_ids)
            & Q(group__roles__permissions__codename=perm)
            & Q(group__components__isnull=True)
            & Q(group__componentlists__isnull=True)
            & ~Q(group__project_selection=SELECTION_COMPONENT_LIST)
            & Q(group__defining_workspace__isnull=True)
            & (
                Q(group__defining_project__isnull=True)
                | Q(group__defining_project_id=F("pk"))
            )
        )

        # Site-wide permissions
        if not explicit:
            for access, selection in (
                (Project.ACCESS_PUBLIC, -SELECTION_ALL_PUBLIC),
                (Project.ACCESS_PROTECTED, -SELECTION_ALL_PROTECTED),
                (None, -SELECTION_ALL),
            ):
                if any(
                    permissions is not None
                    and perm in permissions
                    and (langs is None or not langs.membership_limited)
                    for permissions, langs in self.project_permissions[selection]
                ):
                    if access is None:
                        condition = Q()
                        break
                    condition |= Q(access_control=access)
        if not self.is_superuser:
            blocked_ids = {
                project_id
                for project_id, permissions in self.project_permissions.items()
                if permissions == [(None, None)]
            }
            if blocked_ids:
                condition &= ~Q(pk__in=blocked_ids)
        return Project.objects.filter(condition).distinct().order()

    def workspace_ids_with_perm(self, perm: str) -> set[uuid.UUID]:
        if self.is_superuser:
            # ruff: ignore[import-outside-top-level]
            from weblate.workspaces.models import Workspace

            return set(Workspace.objects.values_list("pk", flat=True))
        return {
            workspace_id
            for workspace_id, permissions in self.workspace_permissions.items()
            if perm in permissions
        }

    def workspaces_with_perm(self, perm: str):
        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import Workspace

        if self.is_superuser:
            return Workspace.objects.order()
        return Workspace.objects.filter(
            pk__in=self.workspace_ids_with_perm(perm)
        ).order()

    def get_visible_name(self) -> str:
        """Get full name from database or username."""
        if not self.full_name or CRUD_RE.match(self.full_name):
            return self.username
        return self.full_name

    def get_author_name(self, address: str | None = None) -> str:
        """Return formatted author name with e-mail."""
        return format_address(
            self.profile.get_commit_name(), address or self.profile.get_commit_email()
        )

    @transaction.atomic
    def add_team(
        self,
        request: AuthenticatedHttpRequest | None,
        team: Group,
        *,
        user: User | None = None,
    ) -> None:
        _membership, created = TeamMembership.objects.get_or_create(
            user=self, group=team
        )
        if cache := getattr(self, "_prefetched_objects_cache", None):
            cache.pop("groups", None)
            cache.pop("team_memberships", None)
        if created:
            self._audit_team_change(request, team, activity="team-add", actor=user)

    @transaction.atomic
    def remove_team(
        self,
        request: AuthenticatedHttpRequest | None,
        team: Group,
        *,
        actor: User | None = None,
    ) -> None:
        from weblate.auth.audit import audit_actor, audit_team_changes  # ruff: ignore[import-outside-top-level]

        resolved_actor = audit_actor(request, actor)
        if not self.team_memberships.filter(group=team).exists():
            return
        if resolved_actor is None:
            self.groups.remove(team)
        else:
            with audit_team_changes(team, resolved_actor, request):
                self.groups.remove(team)
        self._audit_team_change(
            request, team, activity="team-remove", actor=resolved_actor
        )

    def store_audit_state(
        self,
        *,
        group_ids: set[int] | None = None,
        is_superuser: bool | None = None,
        original: User | None = None,
    ) -> None:
        if self._audit_state is not None:
            msg = "Audit state is already stored!"
            raise ValueError(msg)
        original = original or self
        self._audit_state = self.AuditState(
            group_ids=(
                set(original.groups.values_list("id", flat=True))
                if group_ids is None
                else group_ids
            ),
            is_superuser=original.is_superuser
            if is_superuser is None
            else is_superuser,
            is_active=original.is_active,
            has_expiry=bool(original.date_expires),
            identity={
                name: getattr(original, name)
                for name in ("username", "full_name", "email")
            },
        )

    def log_audit_state(
        self,
        request: AuthenticatedHttpRequest | None,
        *,
        actor: User | None = None,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.models import AuditLog

        audit_state = self._audit_state
        self._audit_state = None
        if audit_state is None:
            return

        for name, old in audit_state.identity.items():
            new = getattr(self, name)
            if old != new:
                AuditLog.objects.create(
                    self, request, name, actor=actor, old=old, new=new
                )
        if (
            audit_state.is_active != self.is_active
            and self.full_name != "Deleted User"
            and not self.is_anonymous
        ):
            activity = "enabled" if self.is_active else "disabled"
            if (
                not self.is_active
                and audit_state.has_expiry
                and request is None
                and actor is None
            ):
                activity = "disabled-expiry"
            AuditLog.objects.create(self, request, activity, actor=actor)

        self.audit_superuser_change(
            request,
            previous_is_superuser=audit_state.is_superuser,
            actor=actor,
        )
        self.audit_team_membership_changes(
            request,
            previous_group_ids=audit_state.group_ids,
            actor=actor,
        )

    def audit_superuser_change(
        self,
        request: AuthenticatedHttpRequest | None,
        *,
        previous_is_superuser: bool,
        actor: User | None = None,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.models import AuditLog

        if previous_is_superuser == self.is_superuser:
            return

        AuditLog.objects.create(
            user=self,
            request=request,
            activity="superuser-granted" if self.is_superuser else "superuser-revoked",
            actor=actor,
        )

    def audit_team_membership_changes(
        self,
        request: AuthenticatedHttpRequest | None,
        *,
        previous_group_ids: set[int],
        actor: User | None = None,
    ) -> None:
        current_group_ids = set(self.groups.values_list("id", flat=True))

        for team in Group.objects.filter(
            pk__in=current_group_ids - previous_group_ids
        ).order():
            self._audit_team_change(request, team, activity="team-add", actor=actor)
        for team in Group.objects.filter(
            pk__in=previous_group_ids - current_group_ids
        ).order():
            self._audit_team_change(request, team, activity="team-remove", actor=actor)

    def audit_team_access_change(
        self,
        request: AuthenticatedHttpRequest | None,
        team: Group,
        *,
        previous_limit_languages: list[str],
        limit_languages: list[str],
        actor: User | None = None,
    ) -> None:
        self._audit_team_change(
            request,
            team,
            activity="team-change",
            actor=actor,
            previous_limit_languages=previous_limit_languages,
            limit_languages=limit_languages,
        )

    @staticmethod
    def _get_audit_actor_username(
        request: AuthenticatedHttpRequest | None,
        *,
        actor: User | None = None,
    ) -> str | None:
        if actor is not None:
            return actor.username
        if request is not None and request.user.is_authenticated:
            return request.user.username
        return None

    def _audit_team_change(
        self,
        request: AuthenticatedHttpRequest | None,
        team: Group,
        *,
        activity: Literal["team-add", "team-change", "team-remove"],
        actor: User | None = None,
        **params: object,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.models import AuditLog

        AuditLog.objects.create(
            user=self,
            request=request,
            activity=self._get_team_audit_activity(team, activity),
            actor=actor,
            username=self._get_audit_actor_username(request, actor=actor),
            team=team.name,
            **params,
        )

        from weblate.accounts.models import TeamAuditLog  # ruff: ignore[import-outside-top-level]
        from weblate.auth.audit import audit_actor, record_team_event  # ruff: ignore[import-outside-top-level]

        initiating_user = audit_actor(request, actor)
        if initiating_user is not None:
            record_team_event(
                team,
                initiating_user,
                {
                    "team-add": TeamAuditLog.Event.MEMBER_ADDED,
                    "team-change": TeamAuditLog.Event.MEMBER_CHANGED,
                    "team-remove": TeamAuditLog.Event.MEMBER_REMOVED,
                }[activity],
                {"username": self.username, **params},
            )

    @staticmethod
    def _get_team_audit_activity(
        team: Group,
        activity: Literal["team-add", "team-change", "team-remove"],
    ) -> str:
        if team.defining_project_id is None and team.defining_workspace_id is None:
            return f"sitewide-{activity}"
        return activity

    def has_email(self, email: str) -> bool:
        if not email:
            return False
        return (
            bool(self.email and email_key(self.email) == email_key(email))
            or User.objects.filter(
                pk=self.pk, social_auth__verifiedemail__email__iexact=email
            ).exists()
        )


class AutoGroup(models.Model):
    match = RegexField(
        verbose_name=gettext_lazy("Regular expression for e-mail address"),
        max_length=200,
        default="^$",
        help_text=gettext_lazy(
            "Users with e-mail addresses found to match will be added to this team."
        ),
    )
    group = models.ForeignKey(
        Group,
        verbose_name=gettext_lazy("Team to assign"),
        on_delete=models.deletion.CASCADE,
    )

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Automatic team assignment"
        verbose_name_plural = "Automatic team assignments"

    def __str__(self) -> str:
        return f"Automatic rule for {self.group}"


class UserBlock(models.Model):
    user = models.ForeignKey(
        User,
        verbose_name=gettext_lazy("User to block"),
        on_delete=models.deletion.CASCADE,
        db_index=False,
    )
    project = models.ForeignKey(
        Project, verbose_name=gettext_lazy("Project"), on_delete=models.deletion.CASCADE
    )
    expiry = models.DateTimeField(gettext_lazy("Block expiry"), null=True)
    note = models.TextField(
        verbose_name=gettext_lazy("Block note"),
        blank=True,
        help_text=gettext_lazy(
            "Internal notes regarding blocking the user that are not visible to the user."
        ),
    )

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Blocked user"
        verbose_name_plural = "Blocked users"
        # ruff: ignore[mutable-class-default]
        unique_together = [
            ("user", "project"),
        ]

    def __str__(self) -> str:
        return f"{self.user} blocked for {self.project}"


def create_groups(update) -> None:
    """Create standard groups and gives them permissions."""
    # Create permissions and roles
    migrate_permissions(Permission)
    new_roles = migrate_roles(Role, Permission)
    builtin_groups = migrate_groups(Group, Role, update)

    # Create anonymous user
    create_anonymous(User, Group, update)

    # Automatic assignment to the users group
    group = builtin_groups["Users"]
    if not AutoGroup.objects.filter(group=group).exists():
        AutoGroup.objects.create(group=group, match="^.*$")
    group = builtin_groups["Viewers"]
    if not AutoGroup.objects.filter(group=group).exists():
        AutoGroup.objects.create(group=group, match="^.*$")

    if "weblate.workspaces" in settings.INSTALLED_APPS:
        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import Workspace

        for workspace in Workspace.objects.iterator():
            workspace.setup_groups()

    # Create new per project groups
    if new_roles:
        for project in Project.objects.iterator():
            setup_project_groups(Project, project, new_roles=new_roles)


def sync_create_groups(sender, **kwargs) -> None:
    """Create default groups."""
    create_groups(False)


AUTO_GROUP_SCOPE_TIMEOUT = REGEX_TIMEOUT
AUTO_GROUP_TIMEOUT = 10 * REGEX_TIMEOUT


def _auto_group_scope(group: Group) -> tuple[str, int | uuid.UUID] | None:
    if group.defining_project_id is not None:
        return ("project", group.defining_project_id)
    if group.defining_workspace_id is not None:
        return ("workspace", group.defining_workspace_id)
    return None


def auto_assign_group(user: User) -> None:  # ruff: ignore[complex-structure]
    """Automatic group assignment based on user e-mail address."""
    if user.is_anonymous or user.is_bot:
        return
    # Import here because invitations also depend on these models.
    # ruff: ignore[import-outside-top-level]
    from weblate.auth.bots import InternalBot

    # ruff: ignore[import-outside-top-level]
    from weblate.auth.invitations import create_team_invitation

    assigned = set(user.groups.values_list("pk", flat=True))
    pending = Invitation.objects.filter(user=user)
    if user.email:
        pending = Invitation.objects.filter(Q(user=user) | Q(email__iexact=user.email))
    invited = set(pending.values_list("group_id", flat=True))
    scope_spent: dict[tuple[str, int | uuid.UUID], float] = defaultdict(float)
    exhausted_scopes: set[tuple[str, int | uuid.UUID]] = set()
    overall_spent = 0.0
    overall_exhausted = False
    for auto in AutoGroup.objects.select_related("group", "group__defining_project"):
        if auto.group_id in assigned:
            continue
        group = auto.group
        scope = _auto_group_scope(group)
        timeout = REGEX_TIMEOUT
        if scope is not None:
            timeout = min(
                timeout,
                AUTO_GROUP_SCOPE_TIMEOUT - scope_spent[scope],
                AUTO_GROUP_TIMEOUT - overall_spent,
            )
            if timeout <= 0:
                if overall_spent >= AUTO_GROUP_TIMEOUT:
                    if not overall_exhausted:
                        LOGGER.warning(
                            "Automatic team assignment time budget exhausted"
                        )
                        overall_exhausted = True
                elif scope not in exhausted_scopes:
                    LOGGER.warning(
                        "Automatic team assignment time budget exhausted for %s", scope
                    )
                    exhausted_scopes.add(scope)
                continue
        started = monotonic()
        match_started: float | None = None
        try:  # ruff: ignore[too-many-statements-in-try-clause]
            compiled = compile_regex(auto.match)
            if scope is not None:
                timeout = min(
                    timeout,
                    AUTO_GROUP_TIMEOUT - overall_spent - (monotonic() - started),
                )
                if timeout <= 0:
                    continue
            match_started = monotonic()
            matches = regex_match(compiled, user.email or "", timeout=timeout)
        except (regex.error, TimeoutError):
            LOGGER.error("Invalid automatic group rule %s", auto.pk)
            continue
        finally:
            if scope is not None:
                elapsed = monotonic() - started
                overall_spent += elapsed
                if match_started is not None:
                    scope_spent[scope] += monotonic() - match_started
        if not matches:
            continue
        if auto.group.defining_project_id or auto.group.defining_workspace_id:
            if auto.group_id in invited:
                continue
            create_team_invitation(
                author=InternalBot.TEAM_ASSIGNMENT.get_user(),
                group=auto.group,
                project=auto.group.defining_project,
                user=user,
                automatic=True,
            )
            invited.add(auto.group_id)
        else:
            user.add_team(None, auto.group, user=InternalBot.TEAM_ASSIGNMENT.get_user())
        assigned.add(auto.group_id)


@receiver(m2m_changed, sender=ComponentList.components.through)
@disable_for_loaddata
def change_componentlist(sender, instance, action, **kwargs) -> None:
    if not action.startswith("post_"):
        return
    groups = Group.objects.filter(
        componentlists=instance, project_selection=SELECTION_COMPONENT_LIST
    )
    from weblate.auth.audit import audit_team_changes  # ruff: ignore[import-outside-top-level]
    from weblate.utils.change_origin import get_acting_user  # ruff: ignore[import-outside-top-level]

    for group in groups:
        actor = get_acting_user()
        if actor is None:
            group.projects.set(
                Project.objects.filter(component__componentlist=instance), clear=True
            )
        else:
            with audit_team_changes(group, actor):
                group.projects.set(
                    Project.objects.filter(component__componentlist=instance),
                    clear=True,
                )


@receiver(post_delete, sender=TeamMembership)
def remove_deleted_membership_admin(sender, instance, **kwargs) -> None:
    from weblate.auth.audit import audit_admin_removal  # ruff: ignore[import-outside-top-level]

    if Group.admins.through.objects.filter(
        group_id=instance.group_id, user_id=instance.user_id
    ).exists():
        team = Group.objects.filter(pk=instance.group_id).first()
        if team is not None:
            origin = kwargs.get("origin")
            account_deleted = (
                isinstance(origin, User) or getattr(origin, "model", None) is User
            )
            audit_admin_removal(team, instance.user_id, account_deleted=account_deleted)

    Group.admins.through.objects.filter(
        group_id=instance.group_id, user_id=instance.user_id
    ).delete()


@receiver(post_save, sender=User)
@disable_for_loaddata
def auto_group_upon_save(sender, instance, created=False, **kwargs) -> None:
    """Apply automatic group assignment rules."""
    if created:
        auto_assign_group(instance)


def rename_project_team(
    project: Project, team: Group, allocator: TeamNameAllocator, using: str
) -> None:
    old_name = team.name
    team.name = allocator.allocate(old_name)
    # A suffixed built-in duplicate becomes editable while retaining its data.
    team.internal = False
    team.save(update_fields=["name", "internal"])
    project.renamed_teams.append((old_name, team.name))
    transaction.on_commit(
        partial(
            LOGGER.warning,
            "Renamed project team %s to %s in project %s to resolve a team name collision.",
            old_name,
            team.name,
            project.pk,
        ),
        using=using,
    )


def repair_duplicate_project_teams(project: Project, using: str) -> None:
    """Repair legacy duplicates when saving a project's settings."""
    with transaction.atomic(using=using):
        Project.objects.using(using).select_for_update(no_key=True).only("pk").get(
            pk=project.pk
        )
        duplicate_names = list(
            project.defined_groups.values("name")
            .annotate(team_count=Count("pk"))
            .filter(team_count__gt=1)
            .values_list("name", flat=True)
        )
        if not duplicate_names:
            return
        # ruff: ignore[private-member-access]
        allocator = TeamNameAllocator(
            project.defined_groups.values_list("name", flat=True),
            cast("int", Group._meta.get_field("name").max_length),
        )
        retained_names: set[str] = set()
        for team in project.defined_groups.filter(name__in=duplicate_names).order_by(
            "name", "-internal", "pk"
        ):
            if team.name not in retained_names:
                retained_names.add(team.name)
                continue
            rename_project_team(project, team, allocator, using)


@receiver(post_save, sender=Project)
@disable_for_loaddata
def setup_project_groups(
    sender,
    instance,
    created: bool = False,
    new_roles: set[str] | None = None,
    **kwargs,
) -> None:
    """Set up group objects upon saving project."""
    using = kwargs.get("using") or router.db_for_write(Project, instance=instance)
    repair_duplicate_project_teams(instance, using)
    old_access_control = instance.old_access_control
    if old_access_control is models.DEFERRED:
        old_access_control = instance.access_control
    instance.old_access_control = instance.access_control

    old_translation_review = instance.old_translation_review
    if old_translation_review is models.DEFERRED:
        old_translation_review = instance.translation_review
    old_source_review = instance.old_source_review
    if old_source_review is models.DEFERRED:
        old_source_review = instance.source_review

    changed_review = (
        old_translation_review != instance.translation_review
        or old_source_review != instance.source_review
    )
    # Handle no groups as newly created project
    if not created and not instance.defined_groups.exists():
        created = True

    # No changes needed
    if (
        old_access_control == instance.access_control
        and not changed_review
        and not created
        and not new_roles
    ):
        return

    # Do not perform anything with custom ACL
    if instance.access_control == Project.ACCESS_CUSTOM:
        return

    # Choose groups to configure
    if instance.access_control == Project.ACCESS_PUBLIC:
        groups = {"Administration", "Review"}
    else:
        groups = set(ACL_GROUPS.keys())

    # Remove review group if review is not enabled
    if not instance.source_review and not instance.translation_review:
        groups.remove("Review")

    # Remove billing if billing is not installed
    if "weblate.billing" not in settings.INSTALLED_APPS:
        groups.discard("Billing")

    # Filter only newly introduced groups
    if new_roles:
        groups = {group for group in groups if ACL_GROUPS[group] in new_roles}

    # Access control changed
    elif (
        not created
        and (
            instance.access_control == Project.ACCESS_PUBLIC
            or old_access_control in {Project.ACCESS_PROTECTED, Project.ACCESS_PRIVATE}
        )
        and not changed_review
    ):
        # Avoid changing groups on some access control changes:
        # - Public groups are always present, so skip change on changing to public
        # - Change between protected/private means no change in groups
        return

    with transaction.atomic(using=using):
        Project.objects.using(using).select_for_update(no_key=True).only("pk").get(
            pk=instance.pk
        )
        # ruff: ignore[private-member-access]
        max_length = cast("int", Group._meta.get_field("name").max_length)
        allocator = TeamNameAllocator(
            set(instance.defined_groups.values_list("name", flat=True)) | groups,
            max_length,
        )
        for custom in instance.defined_groups.filter(
            internal=False, name__in=groups
        ).order_by("pk"):
            rename_project_team(instance, custom, allocator, using)

        # Selection settings are creation defaults, not part of team identity.
        for group_name in sorted(groups):
            group, created = instance.defined_groups.get_or_create(
                internal=True,
                name=group_name,
                defaults={
                    "project_selection": SELECTION_MANUAL,
                    "language_selection": SELECTION_ALL,
                },
            )
            if not created:
                continue
            group.projects.add(instance)
            group.roles.add(Role.objects.get(name=ACL_GROUPS[group_name]))


class InvitationError(Exception):
    """Base exception for invitation acceptance failures."""


class InvitationExpiredError(InvitationError):
    """Invitation is too old to accept."""


class InvitationUserMismatchError(InvitationError):
    """Invitation can not be accepted by this user."""


class InvitationBlockedAdminError(InvitationError):
    """Invitation would grant incompatible administrative permissions."""


class InvitationRemovedError(InvitationError):
    """Invitation no longer exists, it was revoked or already accepted."""


class Invitation(models.Model):
    """
    User invitation store.

    Either user or e-mail attribute is set, this is to invite current and new users.
    """

    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Internal provenance, never accepted from invitation forms or API inputs.
    backup_authorship = models.BooleanField(default=False, editable=False)
    timestamp = models.DateTimeField(auto_now_add=True)
    author = models.ForeignKey(
        User, on_delete=models.deletion.CASCADE, related_name="created_invitation_set"
    )
    user = models.ForeignKey(
        User,
        on_delete=models.deletion.CASCADE,
        null=True,
        verbose_name=gettext_lazy("User to add"),
        help_text=gettext_lazy(
            "Please type in an existing Weblate account name or e-mail address."
        ),
    )
    username = UsernameField(
        gettext_lazy("Username"),
        max_length=USERNAME_LENGTH,
        blank=True,
        help_text=gettext_lazy(
            "Suggest username for the user. It can be changed later."
        ),
        validators=[validate_username],
    )
    full_name = models.CharField(
        gettext_lazy("Full name"),
        max_length=FULLNAME_LENGTH,
        blank=True,
        help_text=gettext_lazy(
            "Suggest full name for the user. It can be changed later."
        ),
        validators=[validate_fullname],
    )
    group = models.ForeignKey(
        Group,
        verbose_name=gettext_lazy("Team"),
        help_text=gettext_lazy(
            "The user is granted all permissions included in membership of these teams."
        ),
        on_delete=models.deletion.CASCADE,
    )
    email = EmailField(
        gettext_lazy("E-mail"),
        blank=True,
    )
    # Internal provenance, never accepted from invitation forms or API inputs.
    automatic = models.BooleanField(default=False, editable=False)
    # Internal pending grant, never accepted from invitation forms or API inputs.
    team_admin = models.BooleanField(default=False, editable=False)
    is_superuser = models.BooleanField(
        gettext_lazy("Superuser status"),
        default=False,
        help_text=gettext_lazy("User has all possible permissions."),
    )
    allow_local_password = models.BooleanField(
        gettext_lazy("Allow local password setup"),
        default=False,
        help_text=gettext_lazy(
            "Let a new superuser set a password for the administration sign-in page "
            "using the invitation link."
        ),
    )
    limit_languages = models.ManyToManyField(
        "lang.Language",
        verbose_name=gettext_lazy("Limit languages"),
        blank=True,
        help_text=gettext_lazy(
            "Limit permissions from this team to these languages. "
            "Project-wide, component-wide and global permissions from this team "
            "are not granted when a language limit is set. "
            "Empty selection uses the team language selection without additional limit."
        ),
    )

    class Meta:
        required_db_vendor = "postgresql"
        constraints = [  # ruff: ignore[mutable-class-default]
            models.CheckConstraint(
                condition=Q(allow_local_password=False) | Q(is_superuser=True),
                name="weblate_auth_invitation_password_superuser",
            ),
        ]

    def __str__(self) -> str:
        return f"invitation for {self.user or self.email} to {self.group}"

    def get_absolute_url(self) -> str:
        return reverse("invitation", kwargs={"pk": self.uuid})

    @property
    def permits_local_password_signup(self) -> bool:
        return bool(
            self.allow_local_password
            and self.is_superuser
            and self.user_id is None
            and self.email
            and self.group.defining_project_id is None
            and self.group.defining_workspace_id is None
        )

    def is_expired(self) -> bool:
        lifetime = settings.SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD
        return bool(
            lifetime and self.timestamp <= timezone.now() - timedelta(seconds=lifetime)
        )

    def matches_email(self, email: str) -> bool:
        return bool(self.email and email and email_key(self.email) == email_key(email))

    def matches_user(self, user: User) -> bool:
        if self.user_id is not None:
            return self.user_id == user.pk
        return bool(self.email and user.has_email(self.email))

    def send_email(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.notifications import (
            send_notification_email,
        )

        email: str
        if self.email:
            email = self.email
        elif self.user is not None:
            email = self.user.email
        else:
            msg = "Invitation without an e-mail!"
            raise ValueError(msg)

        send_notification_email(
            None,
            [email],
            "invite",
            # The full name can be an e-mail address, so neither is logged
            info=f"invitation for {'existing' if self.user else 'new'} user to {self.group}",
            context={
                "invitation": self,
                "validity": settings.SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD,
            },
            user=self.user,
        )

    @transaction.atomic
    def revoke(self) -> bool:
        """Remove the invitation, returning False if it no longer exists."""
        current = Invitation.objects.select_for_update().filter(pk=self.pk).first()
        if current is None:
            return False
        current.delete()
        return True

    @transaction.atomic
    def accept(
        self,
        request: AuthenticatedHttpRequest | None,
        user: User,
        *,
        local_password_signup: bool = False,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.models import AuditLog
        from weblate.auth.audit import audit_team_changes, lock_team_for_audit  # ruff: ignore[import-outside-top-level]

        # ruff: ignore[import-outside-top-level]
        from weblate.auth.utils import validate_admin_team_assignment

        # Team deletion locks the project and team before cascading to invitations.
        # Read the current team without locking the invitation, then follow that order.
        team = Group.objects.filter(invitation__pk=self.pk).first()
        if team is None:
            msg = "Invitation removed before accept!"
            raise InvitationRemovedError(msg)
        lock_team_for_audit(team)

        # Only the locked row can authorize the grants, self might be stale.
        current = Invitation.objects.select_for_update().filter(pk=self.pk).first()
        if current is None or current.group_id != team.pk:
            msg = "Invitation removed before accept!"
            raise InvitationRemovedError(msg)

        if current.is_expired():
            msg = "Invitation expired on accept!"
            raise InvitationExpiredError(msg)

        if current.allow_local_password != local_password_signup or (
            local_password_signup
            and (
                not current.permits_local_password_signup
                or not current.matches_email(user.email or "")
            )
        ):
            msg = "Invitation cannot be accepted by this signup flow!"
            raise InvitationUserMismatchError(msg)

        if local_password_signup:
            from weblate.auth.invitations import address_has_account  # ruff: ignore[import-outside-top-level]

            if address_has_account(current.email, exclude_user=user):
                msg = "Invitation address already belongs to an account!"
                raise InvitationUserMismatchError(msg)

        # An account removal can commit while this request waits for the team.
        was_active = user.is_active
        try:
            user.refresh_from_db(
                from_queryset=User.objects.select_for_update(no_key=True)
            )
        except User.DoesNotExist as error:
            msg = "User mismatch on accept!"
            raise InvitationUserMismatchError(msg) from error
        if (was_active and not user.is_active) or not current.matches_user(user):
            msg = "User mismatch on accept!"
            raise InvitationUserMismatchError(msg)

        limit_languages = list(current.limit_languages.all())
        try:
            validate_admin_team_assignment(
                user,
                current.group,
                team_admin=current.team_admin or None,
                limit_languages=limit_languages,
            )
        except ValidationError as error:
            raise InvitationBlockedAdminError(error.messages[0]) from error

        if current.is_superuser:
            user.store_audit_state()
            user.is_superuser = True
            user.save(update_fields=["is_superuser"])
            user.log_audit_state(request, actor=current.author)

        AuditLog.objects.create(
            user=user,
            request=request,
            activity="accepted",
            username=current.author.username,
            team_admin=current.team_admin,
        )

        # Match membership removal's project/team-before-membership lock order.
        with audit_team_changes(current.group, current.author, request):
            had_membership = user.team_memberships.filter(group=current.group).exists()
            user.add_team(request, current.group, user=current.author)
            # Apply invitation limits even to existing members; empty clears old limits.
            TeamMembership.objects.get(
                user=user, group=current.group
            ).set_limit_languages(
                limit_languages,
                request,
                actor=current.author,
                audit=had_membership,
            )
            if current.team_admin:
                current.group.admins.add(user)

        if current.group.defining_project:
            user.profile.watched.add(current.group.defining_project)

        if current.backup_authorship:
            from weblate.trans.models.backup import BackupAuthorClaim  # ruff: ignore[import-outside-top-level]

            for claim in BackupAuthorClaim.objects.filter(invitation=current):
                claim.accept(current, user)
        current.delete()


class WeblateAuthConf(AppConf):
    """Authentication settings."""

    # Anonymous user name
    ANONYMOUS_USER_NAME = auth_defaults.DEFAULT_ANONYMOUS_USER_NAME

    INTERNAL_BOT_EMAIL_TEMPLATE = auth_defaults.DEFAULT_INTERNAL_BOT_EMAIL_TEMPLATE

    SESSION_COOKIE_AGE_AUTHENTICATED = (
        auth_defaults.DEFAULT_SESSION_COOKIE_AGE_AUTHENTICATED
    )
    SESSION_COOKIE_AGE_2FA = auth_defaults.DEFAULT_SESSION_COOKIE_AGE_2FA

    class Meta:
        prefix = ""


class AuthenticatedHttpRequest(HttpRequest):
    user: User
    # Added by weblate.accounts.AuthenticationMiddleware
    auser: Callable[[], Awaitable[User]]
    accepted_language: Language

    # type hint for social_auth
    social_strategy: WeblateStrategy

    # type hint for auth
    backend: BaseAuth | None

    # Set by checked account forms before starting e-mail confirmation.
    weblate_email_confirmation: bool

    # type hint for accounts middleware
    weblate_cached_user: User

    # type hint for wladmin
    weblate_support_status: SupportStatusDict

    # type hint for configuration module
    weblate_custom_css: str

    # Overrides django.http.request URL generating
    _current_scheme_host: str


@receiver(post_delete, sender=User)
@receiver(post_delete, sender=Group)
@receiver(post_delete, sender=Project)
@receiver(post_delete, sender="workspaces.Workspace")
def clear_deleted_team_audit_reference(
    sender: type[models.Model], instance: models.Model, using: str, **kwargs: object
) -> None:
    """Also clear references created by membership-deletion signal handlers."""
    from weblate.accounts.models import TeamAuditLog  # ruff: ignore[import-outside-top-level]

    field = {
        User: "actor_id",
        Group: "team_id",
        Project: "project_id",
    }.get(sender, "workspace_id")
    TeamAuditLog.objects.using(using).filter(**{field: instance.pk}).update(
        **{field: None}
    )
