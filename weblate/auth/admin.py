# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, TypeGuard, cast

from django import forms
from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import router, transaction
from django.db.models import Q
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.debug import sensitive_post_parameters

from weblate.accounts.forms import FullNameField, UniqueEmailMixin, UniqueUsernameField
from weblate.accounts.inactivity import account_expiry_days
from weblate.accounts.sessions import retain_password_session
from weblate.accounts.utils import remove_user
from weblate.auth.audit import (
    audit_membership_limits,
    audit_team_changes,
    lock_team_for_audit,
    log_team_changes,
    membership_limits,
    team_state,
)
from weblate.auth.models import AutoGroup, Group, Role, TeamMembership, User
from weblate.auth.utils import validate_team_admin_limit
from weblate.wladmin.mixins import SensitiveModelAdmin
from weblate.wladmin.models import WeblateModelAdmin

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest

    from weblate.auth.models import AuthenticatedHttpRequest


def is_authenticated_request(
    request: HttpRequest,
) -> TypeGuard[AuthenticatedHttpRequest]:
    return isinstance(request.user, User)


def block_group_edit(obj: Group):
    """Whether to allow user editing of a group."""
    return obj and obj.internal


class AutoGroupChangeForm(forms.ModelForm):
    class Meta:
        model = AutoGroup
        # ruff: ignore[django-all-with-model-form]
        fields = "__all__"

    def has_changed(self) -> bool:
        """
        Check whether data differs from initial.

        By always returning true even unchanged inlines will get validated and saved.
        """
        return True


class InlineAutoGroupAdmin(admin.TabularInline):
    model = AutoGroup
    form = AutoGroupChangeForm
    extra = 0

    def has_add_permission(self, request: HttpRequest, obj=None):
        if block_group_edit(obj):
            return False
        return super().has_add_permission(request, obj)

    def has_change_permission(self, request: HttpRequest, obj=None):
        if block_group_edit(obj):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj=None):
        if block_group_edit(obj):
            return False
        return super().has_delete_permission(request, obj)


class UserTeamMembershipForm(forms.ModelForm):
    class Meta:
        model = TeamMembership
        fields = ("group", "limit_languages")

    def clean(self) -> None:
        super().clean()
        group = self.cleaned_data.get("group")
        if group and self.instance.user_id and self.cleaned_data.get("limit_languages"):
            validate_team_admin_limit(
                team_admin=group.admins.filter(pk=self.instance.user_id).exists(),
                limited=True,
            )


class UserTeamMembershipInline(admin.TabularInline):
    form = UserTeamMembershipForm
    model = TeamMembership
    fk_name = "user"
    extra = 0
    autocomplete_fields = ("group",)
    filter_horizontal = ("limit_languages",)


@admin.register(Role)
class RoleAdmin(SensitiveModelAdmin, WeblateModelAdmin):
    list_display = ("name", "builtin_status", "customized_status")

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        field = super().formfield_for_manytomany(db_field, request, **kwargs)
        if db_field.name == "permissions" and field is not None:
            field.help_text = gettext_lazy(
                "Contributor identities are exposed by View contributor identities, Download changes, Manage reports, and access-management permissions. Permissions from all assigned roles are additive."
            )
        return field

    filter_horizontal = ("permissions",)

    @admin.display(boolean=True, description=gettext_lazy("Built-in"))
    def builtin_status(self, obj):
        return obj.is_builtin

    @admin.display(boolean=True, description=gettext_lazy("Customized"))
    def customized_status(self, obj):
        return obj.is_customized

    actions = ("reset_permissions",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("permissions")

    def get_readonly_fields(self, request, obj=None):
        return ("name",) if obj and obj.is_builtin else ()

    def has_delete_permission(self, request: HttpRequest, obj=None):
        if obj and obj.is_builtin:
            return False
        return super().has_delete_permission(request, obj)

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(
            objs, request
        )
        protected.extend(str(obj) for obj in objs if obj.is_builtin)
        return deleted, counts, permissions, protected

    @admin.action(
        description=gettext_lazy("Reset built-in roles to defaults"),
        permissions=["change"],
    )
    def reset_permissions(self, request, queryset):
        roles = [role for role in queryset if role.is_builtin]
        if request.POST.get("confirm"):
            for role in roles:
                role.reset_permissions()
                self.log_change(
                    request, role, "Reset permissions to upstream defaults."
                )
            self.message_user(request, gettext("Built-in role permissions reset."))
            return None
        return TemplateResponse(
            request,
            "admin/auth/role/reset.html",
            {
                **self.admin_site.each_context(request),
                "title": gettext("Reset built-in roles to defaults"),
                "roles": roles,
                "opts": self.opts,
                "action_checkbox_name": ACTION_CHECKBOX_NAME,
            },
        )


class WeblateUserChangeForm(UserChangeForm):
    class Meta:
        model = User
        fields = "__all__"
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "username": UniqueUsernameField,
            "full_name": FullNameField,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if email := self.fields.get("email"):
            email.required = True
        if username := self.fields.get("username"):
            cast("UniqueUsernameField", username).valid = self.instance.username
        for name in self.instance.protected_account_fields:
            if field := self.fields.get(name):
                field.disabled = True


class WeblateUserCreationForm(UserCreationForm, UniqueEmailMixin):
    validate_unique_mail = True

    class Meta:
        model = User
        fields = ("username", "email", "full_name")
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "username": UniqueUsernameField,
            "full_name": FullNameField,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["email"].required = True


class WeblateAuthAdmin(SensitiveModelAdmin, WeblateModelAdmin):
    def get_deleted_objects(self, objs, request: HttpRequest):
        (
            deleted_objects,
            model_count,
            perms_needed,
            protected,
        ) = super().get_deleted_objects(objs, request)
        # Discard permission check for objects where deletion in admin is disabled
        # This behaves differently depending on Django version
        perms_needed.discard("profile")
        perms_needed.discard("User profile")
        perms_needed.discard("audit_log")
        perms_needed.discard("audit log")
        perms_needed.discard("Audit log entry")
        perms_needed.discard("verified_email")
        perms_needed.discard("verified email")
        perms_needed.discard("verified e-mail")
        perms_needed.discard("Verified email")
        perms_needed.discard("Verified e-mail")
        return deleted_objects, model_count, perms_needed, protected


@admin.register(User)
class WeblateUserAdmin(WeblateAuthAdmin, UserAdmin):
    """
    Custom UserAdmin class.

    Used to add listing of group membership and whether a user is active.
    """

    list_display = (
        "username",
        "email",
        "full_name",
        "user_groups",
        "is_active",
        "is_bot",
        "is_superuser",
    )
    search_fields = (
        "username",
        "full_name",
        "email",
        "groups__name",
        "groups__defining_project__name",
        "groups__defining_project__slug",
        "groups__defining_workspace__name",
    )
    form = WeblateUserChangeForm
    add_form = WeblateUserCreationForm
    inlines = (UserTeamMembershipInline,)
    add_fieldsets = (
        (None, {"fields": ("username",)}),
        (gettext_lazy("Personal info"), {"fields": ("full_name", "email")}),
        (gettext_lazy("Authentication"), {"fields": ("password1", "password2")}),
    )
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        (gettext_lazy("Personal info"), {"fields": ("full_name", "email")}),
        (
            gettext_lazy("Permissions"),
            {"fields": ("is_active", "is_bot", "is_superuser")},
        ),
        (
            gettext_lazy("Important dates"),
            {"fields": ("last_login", "date_joined", "date_expires")},
        ),
    )
    list_filter = ("is_superuser", "is_active", "is_bot")
    filter_horizontal = ()

    @staticmethod
    def locks_account_edit(request: HttpRequest) -> bool:
        match = request.resolver_match
        return bool(
            request.method == "POST"
            and match is not None
            and match.url_name
            in {
                "weblate_auth_user_change",
                "auth_user_password_change",
            }
            and account_expiry_days()
        )

    def get_queryset(self, request):
        queryset = super().get_queryset(request).prefetch_related("groups")
        if self.locks_account_edit(request):
            queryset = queryset.select_for_update(of=("self",), no_key=True)
        if request.user.is_bot:
            queryset = queryset.annotate(is_own_bot=Q(pk=request.user.pk, is_bot=True))
        return queryset

    def user_groups(self, obj):
        """Display comma separated list of user groups."""
        return ",".join(group.name for group in obj.groups.all())

    def action_checkbox(self, obj):
        if obj.is_internal or getattr(obj, "is_own_bot", False):
            return ""
        return super().action_checkbox(obj)

    def response_action(self, request, queryset, *args, **kwargs):
        # Selecting all results also includes rows without checkboxes.
        if request.user.is_bot:
            queryset = queryset.exclude(pk=request.user.pk, is_bot=True)
        return super().response_action(request, queryset, *args, **kwargs)

    def has_change_permission(self, request: HttpRequest, obj=None):
        if obj and obj.account_edit_blocked(request.user):
            return False
        return super().has_change_permission(request, obj)

    @method_decorator(sensitive_post_parameters())
    def user_change_password(
        self,
        request: HttpRequest,
        id: str,  # ruff: ignore[builtin-parameter-shadowing]  # Django's URL keyword.
        form_url: str = "",
    ):
        # Django opens its own transaction for the regular change form.
        if self.locks_account_edit(request):
            with transaction.atomic(using=router.db_for_write(self.model)):
                return self.change_password_with_verification(request, id, form_url)
        return self.change_password_with_verification(request, id, form_url)

    def change_password_with_verification(
        self, request: HttpRequest, object_id: str, form_url: str
    ):
        if request.method == "POST" and self.requires_admin_verification(request):
            obj = self.get_object(request, unquote(object_id))
            if obj is not None and self.has_change_permission(request, obj):
                return self.verify_admin_request(request)
        with retain_password_session(request):
            return super().user_change_password(request, object_id, form_url)

    def has_delete_permission(self, request: HttpRequest, obj=None):
        if obj and obj.account_edit_blocked(request.user):
            return False
        return super().has_delete_permission(request, obj)

    def delete_model(self, request: HttpRequest, obj) -> None:
        """Given a model instance delete it from the database."""
        if obj.account_edit_blocked(request.user):
            raise PermissionDenied
        if not is_authenticated_request(request):
            raise PermissionDenied
        remove_user(obj, request)

    def delete_queryset(self, request: HttpRequest, queryset) -> None:
        """Given a queryset, delete it from the database."""
        for obj in queryset.iterator():
            self.delete_model(request, obj)

    def save_model(self, request: HttpRequest, obj, form, change) -> None:
        form.team_membership_limits_before = membership_limits(obj)
        if change and obj.account_edit_blocked(request.user):
            raise PermissionDenied
        if change:
            original = User.objects.get(pk=obj.pk)
            form.instance.store_audit_state(original=original)
        else:
            form.instance.store_audit_state(group_ids=set(), is_superuser=False)

        super().save_model(request, obj, form, change)

    def save_related(self, request: HttpRequest, form, formsets, change) -> None:
        super().save_related(request, form, formsets, change)
        if not is_authenticated_request(request):
            raise PermissionDenied
        form.instance.log_audit_state(request)
        before = getattr(form, "team_membership_limits_before", None)
        if before is not None:
            audit_membership_limits(form.instance, before, request.user, request)


class GroupChangeForm(forms.ModelForm):
    class Meta:
        model = Group
        # ruff: ignore[django-all-with-model-form]
        fields = "__all__"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if "components" in self.fields:
            components = self.fields["components"]
            components.queryset = components.queryset.select_related(
                "project",
                "category__project",
                "category__category__project",
                "category__category__category__project",
            )

    def clean(self) -> None:
        super().clean()
        if self.instance.pk and (admins := self.cleaned_data.get("admins")):
            validate_team_admin_limit(
                team_admin=True,
                limited=self.instance.memberships.filter(
                    user__in=admins, limit_languages__isnull=False
                ).exists(),
            )
        has_componentlist = bool(self.cleaned_data["componentlists"])
        has_project = bool(self.cleaned_data["projects"])
        has_component = bool(self.cleaned_data["components"])
        if has_componentlist:
            fields = []
            if has_project:
                fields.append("projects")
            if has_component:
                fields.append("components")
            if fields:
                raise ValidationError(
                    {
                        field: gettext(
                            "This is not used when a component list is selected."
                        )
                        for field in fields
                    }
                )
        elif has_component and has_project:
            raise ValidationError(
                {"projects": gettext("This is not used when a component is selected.")}
            )


@admin.register(Group)
class WeblateGroupAdmin(WeblateAuthAdmin):
    workspace_display_field = "defining_workspace"
    save_as = True
    model = Group
    form = GroupChangeForm
    inlines = (InlineAutoGroupAdmin,)
    search_fields = (
        "name",
        "defining_project__name",
        "defining_project__slug",
        "defining_workspace__name",
    )
    list_select_related = ("defining_project", "defining_workspace")
    autocomplete_fields = (
        "defining_project",
        "defining_workspace",
        "projects",
        "components",
        "componentlists",
        "admins",
    )
    ordering = ("defining_project__name", "defining_workspace__name", "name")
    list_filter = ("internal", "project_selection", "language_selection")
    filter_horizontal = (
        "roles",
        "languages",
    )
    list_display = ("name", "defining_project", "workspace_label")

    def action_checkbox(self, obj):
        if obj.internal:
            return ""
        return super().action_checkbox(obj)

    def has_delete_permission(self, request: HttpRequest, obj=None):
        if obj and obj.internal:
            return False
        return super().has_delete_permission(request, obj)

    def has_change_permission(self, request: HttpRequest, obj=None):
        if block_group_edit(obj):
            return False
        return super().has_change_permission(request, obj)

    def save_model(self, request: HttpRequest, obj, form, change) -> None:
        """
        Fix saving of automatic language/project selection, part 1.

        Preserve the persisted definition before Django saves the form fields.
        """
        lock_team_for_audit(obj)
        if not is_authenticated_request(request):
            raise PermissionDenied
        obj.team_audit_before = team_state(obj)
        super().save_model(request, obj, form, change)

    def save_related(self, request: HttpRequest, form, formsets, change) -> None:
        """
        Fix saving of automatic language/project selection, part 2.

        Save the form's own instance after selection normalization, then record
        the complete change including related fields and automatic rules.
        """
        if not is_authenticated_request(request):
            raise PermissionDenied
        super().save_related(request, form, formsets, change)
        form.instance.save()
        log_team_changes(
            form.instance, form.instance.team_audit_before, request.user, request
        )

    def delete_model(self, request: HttpRequest, obj: Group) -> None:
        if not is_authenticated_request(request):
            raise PermissionDenied
        with audit_team_changes(obj, request.user, request):
            super().delete_model(request, obj)

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[Group]) -> None:
        for team in queryset:
            self.delete_model(request, team)
