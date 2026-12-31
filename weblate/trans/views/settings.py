# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import aget_object_or_404, get_object_or_404, redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.translation import gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView, View

from weblate.accounts.continuation import (
    Submission,
    sensitive_operation,
    stage_sensitive_submission,
)
from weblate.accounts.utils import (
    has_recent_sensitive_verification,
    require_sensitive_verification,
)
from weblate.auth.utils import get_team_rename_warnings
from weblate.checks.locks import lock_check_workspaces
from weblate.trans.backups import (
    PROJECTBACKUP_PREFIX,
    get_project_backup_download_storage,
    get_project_backup_download_url,
    list_backups,
)
from weblate.trans.forms import (
    AddCategoryForm,
    AnnouncementForm,
    BaseDeleteForm,
    CategoryDeleteForm,
    CategoryRenameForm,
    CategorySettingsForm,
    ComponentDeleteForm,
    ComponentLinkAddForm,
    ComponentLinkCategoryForm,
    ComponentRenameForm,
    ComponentSettingsForm,
    ProjectMoveForm,
    ProjectRenameForm,
    ProjectSettingsForm,
    WorkflowSettingForm,
)
from weblate.trans.mixins import RepositoryStorageMoveError
from weblate.trans.models import (
    Announcement,
    Category,
    Component,
    ComponentLink,
    Project,
    Translation,
    WorkflowSetting,
)
from weblate.trans.repository import can_access_repository_operation_task
from weblate.trans.tasks import (
    category_removal,
    component_removal,
    create_project_backup,
    project_removal,
    remove_project_backup_download,
    validate_category_removal,
    validate_component_removal,
    validate_project_removal,
)
from weblate.trans.util import redirect_param, render
from weblate.trans.workspace_move import get_project_move_plan_error
from weblate.utils import messages
from weblate.utils.celery import get_task_metadata
from weblate.utils.errors import log_handled_exception
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.messages import store_task_completion_message
from weblate.utils.random import get_random_identifier
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.utils.views import (
    aparse_path,
    handle_repository_lock_timeout,
    parse_path,
    show_form_errors,
)
from weblate.vcs.base import RepositoryError, RepositoryTemplateError
from weblate.workspaces.forms import WorkspaceSettingsForm
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Generator

    from django.http import HttpResponseRedirect

    from weblate.auth.models import AuthenticatedHttpRequest, User


def _show_repository_lock_timeout(request: AuthenticatedHttpRequest) -> None:
    messages.error(
        request,
        gettext(
            "There appears to be an ongoing operation on the repository. Please try again later."
        ),
    )


@never_cache
@login_required
def change(request: AuthenticatedHttpRequest, path):
    obj = parse_path(
        request, path, (Component, Project, ProjectLanguage, Category, Workspace)
    )
    if isinstance(obj, Workspace):
        if not request.user.has_perm("workspace.edit", obj):
            raise Http404
        return change_workspace(request, obj)

    if not request.user.has_perm(obj.settings_permission, obj):
        raise Http404

    if isinstance(obj, Component):
        try:
            return change_component(
                request, obj, request.POST if request.method == "POST" else None
            )
        except WeblateLockTimeoutError:
            if request.method != "POST":
                raise
            _show_repository_lock_timeout(request)
            return redirect("settings", path=obj.get_url_path())
    if isinstance(obj, Category):
        if request.method == "POST":
            with locked_category_settings(obj) as current_category:
                request.user.clear_permissions_cache()
                if not request.user.has_perm(
                    current_category.settings_permission, current_category
                ):
                    raise Http404
                return change_category(request, current_category)
        return change_category(request, obj)
    if isinstance(obj, ProjectLanguage):
        return change_project_language(request, obj)
    if request.method == "POST":
        with transaction.atomic():
            current = lock_project(obj)
            request.user.clear_permissions_cache()
            if not request.user.has_perm(current.settings_permission, current):
                raise Http404
            return change_project(request, current, request.POST)
    return change_project(
        request, obj, request.POST if request.method == "POST" else None
    )


def lock_project(obj: Project) -> Project:
    """Lock and reload a project before validating a settings or move form."""
    return Project.objects.select_for_update(no_key=True).get(pk=obj.pk)


def change_workspace(request: AuthenticatedHttpRequest, obj: Workspace):
    if request.method == "POST":
        with transaction.atomic():
            lock_check_workspaces({obj.pk}, exclusive=True)
            obj = get_object_or_404(
                Workspace.objects.select_for_update(no_key=True), pk=obj.pk
            )
            request.user.clear_permissions_cache()
            if not request.user.has_perm("workspace.edit", obj):
                raise Http404
            settings_form = WorkspaceSettingsForm(request.POST, instance=obj)
            if settings_form.is_valid():
                settings_form.save()
                messages.success(request, gettext("Settings saved"))
                return redirect("settings", path=obj.get_url_path())
            obj.refresh_from_db(fields=["name", "name_managed"])
        messages.error(
            request, gettext("Invalid settings. Please check the form for errors.")
        )
    else:
        settings_form = WorkspaceSettingsForm(instance=obj)

    return render(
        request,
        "project-settings.html",
        {
            "object": obj,
            "workspace": obj,
            "form": settings_form,
            "title": obj.get_display_name(),
        },
    )


def change_project(request: AuthenticatedHttpRequest, obj, data=None):
    if data is not None:
        settings_form = ProjectSettingsForm(request, data, instance=obj)
        if settings_form.is_valid():
            if {"access_control", "public_sharing", "enforced_2fa"} & set(
                settings_form.changed_data
            ) and not has_recent_sensitive_verification(request):
                return stage_sensitive_submission(
                    request, "project-settings", request.path, object_id=obj.pk
                )
            settings_form.save()
            messages.success(request, gettext("Settings saved"))
            for warning in get_team_rename_warnings(obj.renamed_teams):
                messages.warning(request, warning)
            return redirect("settings", path=obj.get_url_path())
        messages.error(
            request, gettext("Invalid settings. Please check the form for errors.")
        )
    else:
        settings_form = ProjectSettingsForm(request, instance=obj)

    return render(
        request,
        "project-settings.html",
        {"object": obj, "form": settings_form},
    )


def change_project_language(request: AuthenticatedHttpRequest, obj):
    try:
        instance = obj.project.workflowsetting_set.get(language=obj.language)
    except WorkflowSetting.DoesNotExist:
        instance = None

    if request.method == "POST":
        settings_form = WorkflowSettingForm(
            request.POST, instance=instance, project=obj.project, language=obj.language
        )
        if settings_form.is_valid():
            settings_form.instance.project = obj.project
            settings_form.instance.language = obj.language
            try:
                settings_form.save()
            except ValidationError as error:
                settings_form.add_error(None, error)
            else:
                messages.success(request, gettext("Settings saved"))
                return redirect("settings", path=obj.get_url_path())
        messages.error(
            request, gettext("Invalid settings. Please check the form for errors.")
        )
    else:
        settings_form = WorkflowSettingForm(
            instance=instance, project=obj.project, language=obj.language
        )

    return render(
        request,
        "project-language-settings.html",
        {"object": obj, "form": settings_form},
    )


def change_category(request: AuthenticatedHttpRequest, obj):
    if request.method == "POST":
        settings_form = CategorySettingsForm(request, request.POST, instance=obj)
        if settings_form.is_valid():
            settings_form.save()
            messages.success(request, gettext("Settings saved"))
            return redirect("settings", path=obj.get_url_path())
        messages.error(
            request, gettext("Invalid settings. Please check the form for errors.")
        )
    else:
        settings_form = CategorySettingsForm(request, instance=obj)

    return render(
        request,
        "project-settings.html",
        {"project": obj.project, "object": obj, "form": settings_form},
    )


def change_component(request: AuthenticatedHttpRequest, obj, data=None):
    if not request.user.has_perm("component.edit", obj):
        raise Http404

    if data is not None:
        with obj.locked_for_update() as locked_obj:
            form = ComponentSettingsForm(request, data, instance=locked_obj)
            # Check before validation: Component.clean() can switch the branch
            # of the live checkout and commit pending changes.
            if (
                form.changes_sensitive_access()
                and not has_recent_sensitive_verification(request)
            ):
                return stage_sensitive_submission(
                    request, "component-settings", request.path, object_id=obj.pk
                )
            if form.is_valid():
                form.save()
                messages.success(request, gettext("Settings saved"))
                return redirect("settings", path=locked_obj.get_url_path())
            messages.error(
                request, gettext("Invalid settings. Please check the form for errors.")
            )
            # Get a fresh copy of object, otherwise it will use unsaved changes
            # from the failed form
            locked_obj.refresh_from_db()
            locked_obj.restore_repo_configuration()
            obj = locked_obj
    else:
        form = ComponentSettingsForm(request, instance=obj)

    if obj.repo_needs_merge():
        messages.warning(
            request,
            gettext(
                "The repository is outdated. You might not get "
                "expected results until you update it."
            ),
        )

    return render(
        request,
        "component-settings.html",
        {"project": obj.project, "object": obj, "form": form},
    )


@sensitive_operation("project-settings")
def submit_project_settings(request, submission: Submission, object_id: int):
    obj = get_object_or_404(Project, pk=object_id)
    request.user.check_access(obj)
    if not request.user.has_perm(obj.settings_permission, obj):
        raise Http404
    return change_project(request, obj, submission.data)


@sensitive_operation("component-settings")
def submit_component_settings(request, submission: Submission, object_id: int):
    obj = get_object_or_404(Component.objects.select_related("project"), pk=object_id)
    request.user.check_access_component(obj)
    if not request.user.has_perm(obj.settings_permission, obj):
        raise Http404
    try:
        return change_component(request, obj, submission.data)
    except WeblateLockTimeoutError:
        _show_repository_lock_timeout(request)
        return redirect("settings", path=obj.get_url_path())


@never_cache
@login_required
@require_POST
@transaction.atomic
def dismiss_alert(request: AuthenticatedHttpRequest, path):
    obj = parse_path(request, path, (Component,))

    try:
        alert = (
            obj.alert_set.filter_visible_conflicts(request.user)
            .select_for_update(of=("self",))
            .get(name=request.POST["dismiss"])
        )
    except ObjectDoesNotExist:
        pass
    else:
        if not alert.can_user_dismiss(request.user):
            raise Http404
        alert.dismiss(request.user, request.POST.get("reason", ""))

    return redirect_param(obj, "#alerts")


@login_required
@require_POST
@handle_repository_lock_timeout
@transaction.atomic
def remove(request: AuthenticatedHttpRequest, path):
    obj = parse_path(
        request,
        path,
        (Translation, Component, Project, ProjectLanguage, CategoryLanguage, Category),
    )

    if not request.user.has_perm(obj.remove_permission, obj):
        raise PermissionDenied

    if isinstance(obj, Component):
        form_class = ComponentDeleteForm
    elif isinstance(obj, Category):
        form_class = CategoryDeleteForm
    else:
        form_class = BaseDeleteForm
    form = form_class(obj, request.POST)
    if not form.is_valid():
        show_form_errors(request, form)
        return redirect_param(obj, "#organize")

    try:
        _validate_removal_scope(obj)
    except ValidationError as error:
        form.add_error(None, error)
        show_form_errors(request, form)
        return redirect_param(obj, "#organize")

    try:
        return _perform_removal(request, obj, form)
    except RepositoryTemplateError as error:
        log_handled_exception("Could not remove translation")
        messages.error(request, error.get_message(gettext))
        return redirect_param(obj, "#organize")


@transaction.atomic
def _perform_removal(
    request: AuthenticatedHttpRequest,
    obj: Translation
    | Component
    | Category
    | Project
    | ProjectLanguage
    | CategoryLanguage,
    form: BaseDeleteForm,
) -> HttpResponseRedirect:
    parent: Component | Category | Project | str
    if isinstance(obj, Translation):
        parent = obj.component
        obj.remove(request.user)
        messages.success(request, gettext("The translation has been removed."))
    elif isinstance(obj, Component):
        parent = obj.category or obj.project
        component_removal.delay(
            obj.pk, request.user.pk, form.cleaned_data["delete_memory"]
        )
        messages.success(
            request,
            gettext("The translation component was scheduled for removal."),
        )
    elif isinstance(obj, Category):
        parent = obj.category or obj.project
        category_removal.delay(
            obj.pk, request.user.pk, form.cleaned_data["delete_memory"]
        )
        messages.success(request, gettext("The category was scheduled for removal."))
    elif isinstance(obj, Project):
        parent = reverse("home")
        project_removal.delay(obj.pk, request.user.pk)
        messages.success(request, gettext("The project was scheduled for removal."))
    elif isinstance(obj, (ProjectLanguage, CategoryLanguage)):
        author = request.user.get_author_name()
        # Database rollback cannot undo repository commits. Render every message
        # before removing anything, then reuse the prepared messages.
        removals = [
            (
                translation,
                translation.get_commit_message(
                    author, template=translation.component.effective_delete_message
                ),
            )
            for translation in obj.action_translation_set.prefetch().order_by("pk")
        ]
        for translation, commit_message in removals:
            translation.remove(request.user, commit_message=commit_message)

        if isinstance(obj, ProjectLanguage):
            parent = obj.project
            messages.success(request, gettext("A language in the project was removed."))
        else:
            parent = obj.category
            messages.success(
                request, gettext("A language in the category was removed.")
            )

    return redirect(parent)


def _validate_removal_scope(
    obj: Component
    | Category
    | Project
    | Translation
    | ProjectLanguage
    | CategoryLanguage,
) -> None:
    if isinstance(obj, Component):
        validate_component_removal(obj.pk)
    elif isinstance(obj, Category):
        validate_category_removal(obj)
    elif isinstance(obj, Project):
        validate_project_removal(obj)


@contextmanager
def locked_category_settings(obj: Category) -> Generator[Category, None, None]:
    """Lock the current project tree before the category row for settings edits."""
    while True:
        project_id = Category.objects.values_list("project_id", flat=True).get(
            pk=obj.pk
        )
        with Category.category_tree_lock(project_id), transaction.atomic():
            current = Category.objects.select_for_update(no_key=True).get(pk=obj.pk)
            if current.project_id != project_id:
                # The category moved while waiting for the old project lock.
                continue
            yield current
            return


@contextmanager
def locked_for_rename(
    obj: Component | Project | Category,
    *,
    target_project_id: int | None = None,
) -> Generator[Component | Project | Category, None, None]:
    if isinstance(obj, Component):
        with ExitStack() as stack:
            try:
                locked_component = stack.enter_context(obj.locked_for_update())
            except RepositoryError as error:
                raise RepositoryStorageMoveError from error
            yield locked_component
        return

    while True:
        if isinstance(obj, Category):
            obj = Category.objects.get(pk=obj.pk)
        source_project_id = obj.project_id if isinstance(obj, Category) else None
        with ExitStack() as stack:
            if isinstance(obj, Category):
                # Category.save() takes the same advisory lock through commit.
                # Lock both ends in one order before repository and category locks.
                project_ids = {obj.project_id}
                if target_project_id is not None:
                    project_ids.add(target_project_id)
                for project_id in sorted(project_ids):
                    stack.enter_context(Category.category_tree_lock(project_id))
            repo_components: dict[int, Component] = {}
            for component in obj.all_repo_components:
                repo_component = component.effective_repo_component
                if repo_component.pk is not None:
                    repo_components[repo_component.pk] = repo_component
            try:
                for component in sorted(
                    repo_components.values(), key=lambda item: item.pk or 0
                ):
                    stack.enter_context(component.repository.lock)
            except RepositoryError as error:
                raise RepositoryStorageMoveError from error
            with transaction.atomic():
                locked_obj = type(obj).objects.select_for_update().get(pk=obj.pk)
                if (
                    isinstance(locked_obj, Category)
                    and locked_obj.project_id != source_project_id
                ):
                    # The category moved while waiting for the old tree lock.
                    continue
                if isinstance(locked_obj, Category):
                    locked_obj.rename_repository_locks = tuple(
                        component.repository.lock
                        for component in repo_components.values()
                    )
                try:
                    yield locked_obj
                finally:
                    if isinstance(locked_obj, Category):
                        del locked_obj.rename_repository_locks
                return


def _category_rename_target_project_id(
    request: AuthenticatedHttpRequest, submission: Submission
) -> int | None:
    try:
        requested_project_id = int(str(submission.data["project"]))
    except (KeyError, ValueError):
        return None
    target_project = Project.objects.filter(pk=requested_project_id).first()
    if target_project is not None and request.user.has_perm(
        "project.edit", target_project
    ):
        return target_project.pk
    return None


def _show_rename_settings_error(
    request: AuthenticatedHttpRequest,
    obj: Component | Project | Category,
    error: ValidationError,
) -> None:
    if isinstance(obj, Component):
        messages.error(
            request,
            format_html(
                '{} <a href="{}">{}</a>',
                gettext(
                    "Could not organize this component because its settings are invalid."
                ),
                reverse("settings", kwargs={"path": obj.get_url_path()}),
                gettext("Open component settings"),
            ),
        )
        for detail in dict.fromkeys(error.messages):
            messages.error(request, detail)
    else:
        messages.error(
            request,
            gettext(
                "Could not change %(obj)s due to an outstanding issue in its settings: %(error)s"
            )
            % {"obj": obj, "error": error},
        )


def perform_rename(
    form_cls,
    request: AuthenticatedHttpRequest,
    submission: Submission,
    path: list[str],
    obj,
    perm: str,
):
    if not request.user.has_perm(perm, obj):
        raise PermissionDenied

    target_project_id = (
        _category_rename_target_project_id(request, submission)
        if isinstance(obj, Category)
        else None
    )
    with locked_for_rename(obj, target_project_id=target_project_id) as locked_obj:
        request.user.clear_permissions_cache()
        if not request.user.has_perm(perm, locked_obj):
            raise PermissionDenied
        if isinstance(locked_obj, Component):
            source_project = locked_obj.project
            source_slug = locked_obj.slug
            source_category_id = locked_obj.category_id
        form = form_cls(request, submission.data, instance=locked_obj)
        if isinstance(locked_obj, (Category, Component)) and not (
            has_recent_sensitive_verification(request)
        ):
            project_field = form["project"]
            try:
                target = project_field.field.clean(project_field.value())
            except ValidationError as error:
                messages.error(request, " ".join(error.messages))
                return redirect_param(locked_obj, "#organize")
            if target.pk != locked_obj.project_id:
                if isinstance(locked_obj, Component) and not request.user.has_perm(
                    "project.edit", locked_obj.project
                ):
                    raise PermissionDenied
                if not request.user.has_perm("project.edit", target):
                    raise PermissionDenied
                return stage_sensitive_submission(
                    request,
                    "rename-translation-object",
                    f"{locked_obj.get_absolute_url()}#organize",
                    path=path,
                    target_id=locked_obj.pk,
                    target_type=type(locked_obj).__name__,
                )

        # Make sure any non-rename related issues are resolved first
        try:
            locked_obj.full_clean()
        except ValidationError as err:
            _show_rename_settings_error(request, locked_obj, err)
            return redirect_param(locked_obj, "#organize")

        if not form.is_valid():
            show_form_errors(request, form)
            # Reload the object from DB to revert possible rejected change
            locked_obj.refresh_from_db()
            return redirect_param(locked_obj, "#organize")

        target = form.cleaned_data.get("project")
        if isinstance(locked_obj, Component):
            path_changed = (
                target != source_project
                or form.cleaned_data["slug"] != source_slug
                or getattr(form.cleaned_data.get("category"), "pk", None)
                != source_category_id
            )
            if path_changed and not request.user.has_perm(
                "project.edit", source_project
            ):
                raise PermissionDenied
            if target != source_project and not request.user.has_perm(
                "project.edit", target
            ):
                raise PermissionDenied
        elif target is not None and not request.user.has_perm("project.edit", target):
            raise PermissionDenied

        # Invalidate old stats
        old_stats = list(locked_obj.stats.get_update_objects())

        obj = form.save()

        # Invalidate new stats
        obj.stats.update_parents(extra_objects=old_stats)

        return redirect(obj)


@login_required
@require_POST
def rename(request: AuthenticatedHttpRequest, path):
    return submit_rename(request, Submission(request.POST, request.GET), path)


@sensitive_operation("rename-translation-object")
def submit_rename(
    request: AuthenticatedHttpRequest,
    submission: Submission,
    path: list[str],
    target_id: int | None = None,
    target_type: str | None = None,
):
    obj = parse_path(request, path, (Component, Project, Category))
    if target_id is not None and (
        obj.pk != target_id or type(obj).__name__ != target_type
    ):
        raise Http404
    try:
        if isinstance(obj, Component):
            return perform_rename(
                ComponentRenameForm, request, submission, path, obj, "component.edit"
            )
        if isinstance(obj, Category):
            return perform_rename(
                CategoryRenameForm, request, submission, path, obj, "project.edit"
            )
        return perform_rename(
            ProjectRenameForm, request, submission, path, obj, "project.edit"
        )
    except WeblateLockTimeoutError:
        _show_repository_lock_timeout(request)
        return redirect_param(obj, "#organize")
    except RepositoryStorageMoveError as error:
        messages.error(request, " ".join(error.messages))
        return redirect_param(obj, "#organize")


@login_required
@require_POST
@transaction.atomic
def move(request: AuthenticatedHttpRequest, path: list[str]) -> HttpResponseRedirect:
    obj = parse_path(request, path, (Project,))
    if not request.user.has_perm("project.edit", obj):
        raise PermissionDenied
    obj = lock_project(obj)
    request.user.clear_permissions_cache()
    if not request.user.has_perm("project.edit", obj):
        raise PermissionDenied

    try:
        obj.full_clean()
    except ValidationError as err:
        messages.error(
            request,
            gettext(
                "Could not change %(obj)s due to an outstanding issue in its "
                "settings: %(error)s"
            )
            % {"obj": obj, "error": err},
        )
        return redirect_param(obj, "#organize")

    form = ProjectMoveForm(request, request.POST, instance=obj)
    if not form.is_valid():
        show_form_errors(request, form)
        obj.refresh_from_db()
        return redirect_param(obj, "#organize")

    workspace = form.cleaned_data["workspace"]
    if (
        workspace is not None
        and workspace.pk != obj.workspace_id
        and "weblate.billing" in settings.INSTALLED_APPS
    ):
        # ruff: ignore[import-outside-top-level]
        from weblate.billing.models import Billing

        try:
            billing = Billing.objects.lock_project_creation(
                workspace.pk, source_workspace_id=obj.workspace_id
            )
        except ValidationError as error:
            form.add_error("workspace", error)
            show_form_errors(request, form)
            return redirect_param(obj, "#organize")
        if not request.user.is_superuser and (
            plan_error := get_project_move_plan_error(obj, billing)
        ):
            form.add_error("workspace", plan_error)
            show_form_errors(request, form)
            return redirect_param(obj, "#organize")

    old_stats = list(obj.stats.get_update_objects())
    moved = form.save()
    moved.stats.update_parents(extra_objects=old_stats)
    messages.success(request, gettext("Project moved."))
    return redirect(moved)


@login_required
@require_POST
def add_category(request: AuthenticatedHttpRequest, path):
    obj = parse_path(request, path, (Project, Category))
    if not request.user.has_perm("project.edit", obj) or not obj.can_add_category:
        raise PermissionDenied
    form = AddCategoryForm(request, obj, request.POST)
    if not form.is_valid():
        show_form_errors(request, form)
        return redirect_param(obj, "#organize")
    try:
        form.save()
    except ValidationError as error:
        # The category tree was changed since validating the form
        form.add_error(None, error.messages)
        show_form_errors(request, form)
        return redirect_param(obj, "#organize")
    return redirect(form.instance)


@login_required
@require_POST
def component_link_add(request: AuthenticatedHttpRequest, path):
    obj = parse_path(request, path, (Component,))
    if not request.user.has_perm("component.edit", obj):
        raise PermissionDenied

    form = ComponentLinkAddForm(
        request.POST, request=request, component=obj, prefix="link_add"
    )
    if form.is_valid():
        project = form.cleaned_data["project"]
        category = form.cleaned_data["category"]
        if not request.user.has_perm("project.edit", project):
            raise PermissionDenied
        _link, created = ComponentLink.objects.get_or_create(
            component=obj, project=project, defaults={"category": category}
        )
        if not created:
            messages.error(
                request,
                gettext("This component is already shared in %s.") % project,
            )
    else:
        show_form_errors(request, form)

    return redirect_param(obj, "#sharing")


@login_required
@require_POST
async def component_link_delete(request: AuthenticatedHttpRequest, path):
    obj = await aparse_path(request, path, (Component,))
    if not request.user.has_perm("component.edit", obj):
        raise PermissionDenied

    link_id = request.POST.get("link_id")
    if link_id is None:
        raise Http404
    try:
        link = await ComponentLink.objects.aget(pk=link_id, component=obj)
    except (ComponentLink.DoesNotExist, ValueError, TypeError) as e:
        raise Http404 from e

    await link.adelete()
    return redirect_param(obj, "#sharing")


@login_required
@require_POST
def component_link_categories(request: AuthenticatedHttpRequest, path):
    obj = parse_path(request, path, (Component,))
    if not request.user.has_perm("component.edit", obj):
        raise PermissionDenied

    # Look up the link first so we can pass the correct project to the form
    link_id = request.POST.get("link_id")
    try:
        link = ComponentLink.objects.get(pk=link_id, component=obj)
    except (ComponentLink.DoesNotExist, ValueError, TypeError) as e:
        raise Http404 from e

    # The category belongs to the target project, same as when adding the link
    if not request.user.has_perm("project.edit", link.project):
        raise PermissionDenied

    form = ComponentLinkCategoryForm(request.POST, project=link.project)
    if form.is_valid():
        link.category = form.cleaned_data["category"]
        link.save(update_fields=["category"])
    else:
        show_form_errors(request, form)

    return redirect_param(obj, "#sharing")


@login_required
@require_POST
async def announcement(request: AuthenticatedHttpRequest, path):
    obj = await aparse_path(
        request,
        path,
        (ProjectLanguage, CategoryLanguage, Translation, Component, Project, Category),
    )

    if not await sync_to_async(request.user.has_perm)("announcement.add", obj):
        raise PermissionDenied

    form = AnnouncementForm(request.POST)
    if not form.is_valid():
        show_form_errors(request, form)
        return await sync_to_async(redirect_param)(obj, "#announcement")

    # Scope specific attributes
    scope = {}
    if isinstance(obj, ProjectLanguage):
        scope["project"] = obj.project
        scope["language"] = obj.language
    elif isinstance(obj, CategoryLanguage):
        scope["category"] = obj.category
        scope["language"] = obj.language
    elif isinstance(obj, Category):
        scope["category"] = obj
    elif isinstance(obj, Translation):
        scope["project"] = obj.component.project
        scope["component"] = obj.component
        scope["language"] = obj.language
    elif isinstance(obj, Component):
        scope["project"] = obj.project
        scope["component"] = obj
    elif isinstance(obj, Project):
        scope["project"] = obj

    await Announcement.objects.acreate(
        user=request.user,
        **scope,
        **form.cleaned_data,
    )

    # Resolving nested category URLs can load ancestors from the database.
    return redirect(await sync_to_async(obj.get_absolute_url)())


@login_required
@require_POST
async def announcement_delete(request: AuthenticatedHttpRequest, pk):
    await request.user.aprepare_permissions()
    announcement = await aget_object_or_404(
        Announcement.objects.filter_access(request.user).select_related(
            "category__project",
            "component__project",
            "language",
            "project",
        ),
        pk=pk,
    )

    if not await sync_to_async(request.user.has_perm)(
        "announcement.delete", announcement
    ):
        raise PermissionDenied

    await announcement.adelete()
    return JsonResponse({"responseStatus": 200})


@login_required
def show_progress(request: AuthenticatedHttpRequest, path):
    """
    Show component update progress.

    The target 'return to' URL can be either the component itself,
    or one of its languages.
    """
    obj = parse_path(request, path, (Project, Category, Component, Translation))
    if isinstance(obj, (Project, Category)):
        return multi_progress(request, obj)

    return component_progress(request, obj)


def can_view_component_progress(user: User, component: Component, task_id: str) -> bool:
    """Authorize shared repository tasks against their complete component scope."""
    repository_task_id = cache.get(component.repository_operation_update_key)
    return repository_task_id != task_id or can_access_repository_operation_task(
        user, task_id
    )


def multi_progress(request: AuthenticatedHttpRequest, obj: Category | Project):
    components_by_task: dict[str, Component] = {}
    for component in obj.all_repo_components:
        if (task_id := component.background_task_id) and can_view_component_progress(
            request.user, component, task_id
        ):
            components_by_task.setdefault(task_id, component)
    components = []
    for component in components_by_task.values():
        task = component.background_task
        if task is None:
            continue
        if task.ready():
            store_task_completion_message(request, task)
        else:
            components.append(component)
    return_target = obj
    return_url = obj.get_absolute_url()
    if not components:
        return redirect(return_url)
    return render(
        request,
        "multi-progress.html",
        {
            "object": obj,
            "return_target": return_target,
            "return_url": return_url,
            "components": components,
        },
    )


def component_progress(request: AuthenticatedHttpRequest, obj: Component | Translation):
    component = obj if isinstance(obj, Component) else obj.component
    if "info" in request.GET:
        return_target = obj
        return_url = obj.get_absolute_url()
    else:
        return_target = component
        return_url = f"{component.get_absolute_url()}#alerts"

    task_id = component.background_task_id
    if task_id is None:
        return redirect(return_url)
    if not can_view_component_progress(request.user, component, task_id):
        msg = "Invalid task"
        raise Http404(msg)

    task = component.background_task
    if task is None:
        return redirect(return_url)
    if task.ready():
        store_task_completion_message(request, task)
        return redirect(return_url)

    metadata = get_task_metadata(task_id)
    progress, log = component.get_progress(request.user)

    return render(
        request,
        "component-progress.html",
        {
            "object": component,
            "return_target": return_target,
            "progress": progress,
            "log": "\n".join(log),
            "return_url": return_url,
            "task_cancellable": (metadata or {}).get("cancellable", True),
        },
    )


class BackupsMixin(View):
    def setup(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:  # type: ignore[override]
        super().setup(request, *args, **kwargs)
        self.obj = parse_path(request, [kwargs["project"]], (Project,))
        if not request.user.has_perm("project.edit", self.obj):
            raise PermissionDenied


@method_decorator(login_required, name="dispatch")
class BackupsView(BackupsMixin, TemplateView):
    template_name = "trans/backups.html"

    def post(self, request: AuthenticatedHttpRequest, *args, **kwargs):
        create_project_backup.delay(self.obj.pk, request.user.pk)
        messages.success(
            request, gettext("Backup scheduled. It will be available soon.")
        )
        return redirect("backups", project=self.obj.slug)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["keep_count"] = settings.PROJECT_BACKUP_KEEP_COUNT
        context["keep_days"] = settings.PROJECT_BACKUP_KEEP_DAYS
        context["object"] = context["project"] = self.obj
        context["backups"] = list_backups(self.obj)
        return context


@method_decorator(login_required, name="dispatch")
class BackupsDownloadView(BackupsMixin):
    @method_decorator(never_cache)
    @method_decorator(require_sensitive_verification)
    def get(self, request: AuthenticatedHttpRequest, *args, **kwargs):
        for backup in list_backups(self.obj):
            if backup["name"] != kwargs["backup"]:
                continue
            # Generate random name for download
            name = os.path.join(
                PROJECTBACKUP_PREFIX, f"{self.obj.slug}-{get_random_identifier(32)}.zip"
            )
            # Copy to static files
            storage = get_project_backup_download_storage()
            with open(backup["path"], "rb") as handle:
                name = storage.save(name, handle)
            # Schedule removal
            if not settings.CELERY_TASK_ALWAYS_EAGER:
                remove_project_backup_download.apply_async(args=(name,), countdown=3600)
            # Redirect to static
            return redirect(get_project_backup_download_url(name))
        raise Http404
