# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext, pgettext
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import DetailView, ListView, UpdateView

from weblate.accounts.continuation import (
    Submission,
    sensitive_operation,
    stage_sensitive_submission,
)
from weblate.accounts.utils import (
    has_recent_sensitive_verification,
    sensitive_verification_redirect,
)
from weblate.addons.models import ADDONS, Addon
from weblate.auth.decorators import check_management_access
from weblate.trans.models import Category, Change, Component, Project
from weblate.utils import messages
from weblate.utils.views import (
    PathViewMixin,
    get_paginator,
    handle_repository_lock_timeout,
    show_form_errors,
)

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpResponseRedirect
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import AuthenticatedHttpRequest


@dataclass(frozen=True)
class AddonListItem:
    instance: Addon
    inherited: bool
    scope_label: StrOrPromise
    scope_description: str
    can_manage: bool


class AddonList(PathViewMixin, ListView):
    paginate_by = None
    model = Addon
    supported_path_types = (None, Component, Project, Category)
    path_object: Component | Project | Category | None
    request: AuthenticatedHttpRequest

    def get_queryset(self):
        if isinstance(self.path_object, Component):
            if not self.request.user.has_perm("component.edit", self.path_object):
                msg = "Can not edit component"
                raise PermissionDenied(msg)
            self.kwargs["component_obj"] = self.path_object
            return Addon.objects.filter_component(self.path_object)
        if isinstance(self.path_object, Category):
            if not self.request.user.has_perm("project.edit", self.path_object.project):
                msg = "Can not edit project"
                raise PermissionDenied(msg)
            self.kwargs["category_obj"] = self.path_object
            return Addon.objects.filter_category(self.path_object)
        if isinstance(self.path_object, Project):
            if not self.request.user.has_perm("project.edit", self.path_object):
                msg = "Can not edit project"
                raise PermissionDenied(msg)
            self.kwargs["project_obj"] = self.path_object
            return Addon.objects.filter_project(self.path_object)

        check_management_access(self.request, "management.addons")
        return Addon.objects.filter_sitewide()

    def _can_manage_addon(self, addon: Addon) -> bool:
        if addon.component:
            return bool(self.request.user.has_perm("component.edit", addon.component))
        if addon.category:
            return bool(
                self.request.user.has_perm("project.edit", addon.category.project)
            )
        if addon.project:
            return bool(self.request.user.has_perm("project.edit", addon.project))
        return bool(
            self.request.user.has_perm("management.use")
            and self.request.user.has_perm("management.addons")
        )

    @staticmethod
    def _get_scope_rank(
        addon: Addon, target: Component | Project | Category | None
    ) -> int:
        if addon.component:
            if addon.component == target:
                return 0
            return 1
        if addon.category:
            if addon.category == target:
                return 0
            return 2
        if addon.project:
            if addon.project == target:
                return 0
            return 3
        if target is None:
            return 0
        return 4

    @staticmethod
    def _get_scope_description(addon: Addon) -> str:
        if addon.component:
            return str(addon.component)
        if addon.category:
            return str(addon.category)
        if addon.project:
            return str(addon.project)
        return gettext("site-wide add-ons")

    @staticmethod
    def _get_scope_label(
        addon: Addon, target: Component | Project | Category | None
    ) -> StrOrPromise:
        if addon.component:
            if addon.repo_scope:
                return pgettext("Add-on scope", "Repository")
            return pgettext("Add-on scope", "Component")
        if addon.category:
            if isinstance(target, Category) and addon.category != target:
                return pgettext("Add-on scope", "Parent category")
            if (
                isinstance(target, Component)
                and addon.category_id != target.category_id
            ):
                return pgettext("Add-on scope", "Parent category")
            return pgettext("Add-on scope", "Category")
        if addon.project:
            return pgettext("Add-on scope", "Project")
        return pgettext("Add-on scope", "Site")

    def _get_visible_queryset(self):
        target = self.path_object
        query = Q()
        if isinstance(target, Component):
            query |= Q(component=target)
            query |= Q(project=target.project)
            query |= Q(component__linked_component=target, repo_scope=True)
            if target.linked_component:
                query |= Q(component=target.linked_component, repo_scope=True)
            category = target.category
            while category is not None:
                query |= Q(category=category)
                category = category.category
            query |= Q(
                component__isnull=True, category__isnull=True, project__isnull=True
            )
        elif isinstance(target, Category):
            category = target
            while category is not None:
                query |= Q(category=category)
                category = category.category
            query |= Q(project=target.project)
            query |= Q(
                component__isnull=True, category__isnull=True, project__isnull=True
            )
        elif isinstance(target, Project):
            query |= Q(project=target)
            query |= Q(
                component__isnull=True, category__isnull=True, project__isnull=True
            )
        else:
            query |= Q(
                component__isnull=True, category__isnull=True, project__isnull=True
            )

        return (
            Addon.objects.filter(query)
            .select_related(
                "component",
                "component__project",
                "category",
                "category__project",
                "project",
            )
            .prefetch_related("event_set")
            .distinct()
        )

    def get_visible_items(self) -> list[AddonListItem]:
        target = self.path_object
        items = []
        for addon in sorted(
            self._get_visible_queryset(),
            key=lambda item: (self._get_scope_rank(item, target), item.pk or 0),
        ):
            inherited = (addon.component or addon.category or addon.project) != target
            can_manage = self._can_manage_addon(addon)
            scope_description = self._get_scope_description(addon)
            if (
                addon.component
                and inherited
                and not self.request.user.can_access_component(addon.component)
            ):
                scope_description = gettext("a component you cannot access")
            items.append(
                AddonListItem(
                    instance=addon,
                    inherited=inherited,
                    scope_label=self._get_scope_label(addon, target),
                    scope_description=scope_description,
                    can_manage=can_manage,
                )
            )
        return items

    def get_success_url(self):
        if self.path_object is None:
            return reverse("manage-addons")
        return reverse("addons", kwargs={"path": self.path_object.get_url_path()})

    def redirect_list(self, message=None):
        if message:
            messages.error(self.request, message)
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        target = self.path_object
        local_addons = list(result["object_list"])
        result["local_object_list"] = local_addons
        result["object_list"] = self.get_visible_items()
        result["inherited_addons"] = any(
            item.inherited for item in result["object_list"]
        )
        result["object"] = target
        result["change_actions"] = Change.ACTIONS_ADDON
        if target is None:
            result["management_page"] = "manage-addons"
            result["last_changes"] = (
                Change.objects.filter(
                    action__in=Change.ACTIONS_ADDON,
                    project__isnull=True,
                    category__isnull=True,
                    component__isnull=True,
                )
                .prefetch_for_render()
                .recent()
            )
        elif isinstance(target, Component):
            result["last_changes"] = (
                target.change_set.filter(action__in=Change.ACTIONS_ADDON)
                .prefetch_for_render()
                .recent(skip_preload="component")
            )
        elif isinstance(target, Category):
            result["last_changes"] = (
                Change.objects.filter(
                    action__in=Change.ACTIONS_ADDON,
                    category=target,
                )
                .prefetch_for_render()
                .recent(skip_preload="category")
            )
        else:
            result["last_changes"] = (
                target.change_set.filter(
                    action__in=Change.ACTIONS_ADDON, component=None
                )
                .prefetch_for_render()
                .recent(skip_preload="project")
            )
        installed = {x.addon_name for x in local_addons}

        component: Component | None = None
        category: Category | None = None
        project: Project | None = None
        if isinstance(target, Component):
            component = target
        elif isinstance(target, Category):
            category = target
        elif isinstance(target, Project):
            project = target

        result["available"] = sorted(
            (
                x(Addon())
                for x in ADDONS.values()
                if x.can_install(
                    component=component, category=category, project=project
                )
                and (x.multiple or x.name not in installed)
            ),
            key=lambda x: x.name,
        )
        result["repository_available"] = []
        result["repository_owner_url"] = None
        if component and component.linked_component:
            owner = component.linked_component
            can_manage_owner = bool(self.request.user.has_perm("component.edit", owner))
            if can_manage_owner:
                result["repository_owner_url"] = reverse(
                    "addons", kwargs={"path": owner.get_url_path()}
                )
                owner_installed = set(owner.addon_set.values_list("name", flat=True))
            else:
                owner_installed = set()
            result["repository_available"] = sorted(
                (
                    addon_class(Addon())
                    for addon_class in ADDONS.values()
                    if addon_class.repo_scope
                    and (
                        not can_manage_owner
                        or (
                            addon_class.can_install(component=owner)
                            and (
                                addon_class.multiple
                                or addon_class.name not in owner_installed
                            )
                        )
                    )
                ),
                key=lambda addon: addon.name,
            )
        if component:
            result["scope"] = "component"
        elif category:
            result["scope"] = "category"
        elif project:
            result["scope"] = "project"
        else:
            result["scope"] = "sitewide"

        return result

    @method_decorator(sensitive_post_parameters())
    def post(self, request: AuthenticatedHttpRequest, **kwargs):
        return self.install(
            request, Submission(request.POST, request.GET, request.FILES)
        )

    @handle_repository_lock_timeout
    def install(
        self,
        request: AuthenticatedHttpRequest,
        submission: Submission,
        *,
        resumed: bool = False,
    ):
        obj = self.path_object
        data = submission.data
        obj_component: Component | None = None
        obj_category: Category | None = None
        obj_project: Project | None = None

        if isinstance(obj, Component):
            obj_component = obj
        elif isinstance(obj, Category):
            obj_category = obj
        elif isinstance(obj, Project):
            obj_project = obj

        name = data.get("name")
        if not name:
            return self.redirect_list(gettext("Invalid add-on name: ”%s”") % name)
        addon = ADDONS.get(name)
        if addon is None:
            return self.redirect_list(gettext("Invalid add-on name: ”%s”") % name)
        installed = {x.addon_name for x in self.get_queryset()}
        if not addon.can_install(
            component=obj_component, category=obj_category, project=obj_project
        ) or (name in installed and not addon.multiple):
            return self.redirect_list(
                gettext("Add-on cannot be installed: ”%s”") % name
            )

        if (
            addon.verify_configuration
            and ("form" in data or not addon.has_settings())
            and not has_recent_sensitive_verification(request)
        ):
            return stage_sensitive_submission(
                request,
                "install-addon",
                self.get_success_url(),
                path=self.kwargs.get("path", ""),
                target=[type(obj).__name__, obj.pk] if obj is not None else None,
            )

        form = addon.get_add_form(
            request.user,
            component=obj_component,
            category=obj_category,
            project=obj_project,
            data=data if "form" in data else None,
        )
        if form is None:
            try:
                created = addon.create(
                    component=obj_component,
                    category=obj_category,
                    project=obj_project,
                    acting_user=request.user,
                )
            except ValidationError as error:
                return self.redirect_list(" ".join(error.messages))
            if addon.stay_on_create:
                return self.redirect_installed(created.instance)
            return self.redirect_list()

        if "form" in data:
            if form.is_valid():
                try:
                    instance = form.save()
                except ValidationError as error:
                    return self.redirect_list(" ".join(error.messages))
                if addon.stay_on_create:
                    return self.redirect_installed(instance)
                return self.redirect_list()
            if resumed:
                show_form_errors(request, form)
                return self.redirect_list()

        addon.pre_install(obj, request)
        integration_addon = addon(
            Addon(component=obj_component, category=obj_category, project=obj_project)
        )
        return self.response_class(
            request=self.request,
            template=["addons/addon_detail.html"],
            context={
                "addon": integration_addon,
                "management_page": "manage-addons" if obj is None else None,
                "form": form,
                "object": self.path_object,
                "integration_instructions": integration_addon.get_integration_instructions(
                    request.user, request=request
                ),
            },
        )

    def redirect_installed(self, instance: Addon) -> HttpResponseRedirect:
        messages.info(
            self.request,
            gettext("Add-on installed, please review integration instructions."),
        )
        return redirect(instance)


@sensitive_operation("install-addon")
def submit_addon_installation(
    request: AuthenticatedHttpRequest,
    submission: Submission,
    path: list[str] | str,
    target: list[str | int] | None,
):
    view = AddonList()
    view.setup(request, path=path)
    obj = view.path_object
    if ([type(obj).__name__, obj.pk] if obj is not None else None) != target:
        raise Http404
    return view.install(request, submission, resumed=True)


class BaseAddonView(DetailView):
    model = Addon
    request: AuthenticatedHttpRequest
    addon_page = ""

    # pylint: disable-next=arguments-differ
    def get_object(self):  # type: ignore[override]
        obj = super().get_object()
        if obj.component and not self.request.user.has_perm(
            "component.edit", obj.component
        ):
            msg = "Can not edit component"
            raise PermissionDenied(msg)
        if obj.category and not self.request.user.has_perm(
            "project.edit", obj.category.project
        ):
            msg = "Can not edit project"
            raise PermissionDenied(msg)
        if obj.project and not self.request.user.has_perm("project.edit", obj.project):
            msg = "Can not edit project"
            raise PermissionDenied(msg)
        if obj.project is None and obj.category is None and obj.component is None:
            check_management_access(self.request, "management.addons")
        return obj

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["object"] = (
            self.object.component or self.object.category or self.object.project
        )
        if result["object"] is None:
            result["management_page"] = "manage-addons"
        result["instance"] = self.object
        result["addon"] = self.object.addon if self.object.is_valid else None
        result["addon_name"] = self.object.addon_name
        result["addon_page"] = self.addon_page
        result["has_components"] = self.object.is_valid and (
            self.object.component_id is None or self.object.repo_scope
        )
        return result


@method_decorator(never_cache, name="dispatch")
class AddonDetail(BaseAddonView, UpdateView):
    template_name_suffix = "_detail"
    object: Addon
    addon_page = "configuration"

    def get_form(self, form_class=None):
        if not self.object.is_valid:
            return None
        return self.object.addon.get_settings_form(
            self.request.user, **self.get_form_kwargs()
        )

    def get_success_url(self):
        return reverse("addon-detail", kwargs={"pk": self.object.pk})

    def get(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        self.object = self.get_object()
        if (
            self.object.is_valid
            and self.object.addon.verify_configuration
            and not has_recent_sensitive_verification(request)
        ):
            return sensitive_verification_redirect(request, self.get_success_url())
        return self.render_to_response(self.get_context_data())

    def trigger_manual_run(self, request: AuthenticatedHttpRequest):
        if not self.object.can_run_manually:
            messages.error(
                request, gettext("This add-on cannot be triggered manually.")
            )
            return redirect(self.get_success_url())

        self.object.schedule_manual_run(user_id=request.user.pk)
        messages.success(request, gettext("Add-on run has been scheduled."))
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        if self.object.is_valid:
            result["integration_instructions"] = (
                self.object.addon.get_integration_instructions(
                    self.request.user, request=self.request
                )
            )
            execution_form = self.object.addon.get_execution_form()
            if execution_form is not None:
                result.setdefault("execution_form", execution_form)
        return result

    def preview_addon(self, request: AuthenticatedHttpRequest):
        form = self.get_form()
        preview_result = None
        if form is not None and form.is_valid():
            try:
                preview_result = self.object.addon.preview(
                    form.cleaned_data.get("workflow"),
                    form.cleaned_data.get("preview_component")
                    or self.object.component_id,
                    form.cleaned_data.get("preview_change"),
                    actor=request.user,
                )
            except ValidationError as error:
                form.add_error(None, error)
        return self.render_to_response(
            self.get_context_data(
                form=form,
                preview_result=json.dumps(preview_result, indent=2, ensure_ascii=False)
                if preview_result is not None
                else None,
            )
        )

    @method_decorator(sensitive_post_parameters())
    def post(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        obj = self.get_object()
        self.object = obj
        if (
            obj.is_valid
            and obj.addon.verify_configuration
            and ("delete" in request.POST or "run" not in request.POST)
            and not has_recent_sensitive_verification(request)
        ):
            return stage_sensitive_submission(
                request, "configure-addon", self.get_success_url(), pk=obj.pk
            )
        if "delete" in request.POST:
            return self.delete_addon()
        if not obj.is_valid:
            messages.error(
                request, gettext("Invalid add-on name: ”%s”") % obj.addon_name
            )
            return redirect(self.get_success_url())
        execution_form = obj.addon.get_execution_form(data=request.POST)
        if (
            "preview" in request.POST
            and obj.addon.has_preview
            and execution_form is None
        ):
            return self.preview_addon(request)
        if "run" in request.POST and execution_form is not None:
            preview_result = None
            if execution_form.is_valid():
                component_id = execution_form.cleaned_data["component"]
                change_id = execution_form.cleaned_data["change"]
                try:
                    if execution_form.cleaned_data["preview"]:
                        preview_result = obj.addon.preview(
                            obj.configuration.get("workflow"),
                            component_id,
                            change_id,
                            actor=request.user,
                        )
                    else:
                        obj.schedule_manual_run(
                            user_id=request.user.pk,
                            component_id=component_id,
                            change_id=change_id,
                        )
                except ValidationError as error:
                    if hasattr(error, "error_dict"):
                        for field, errors in error.error_dict.items():
                            execution_form.add_error(
                                field if field in execution_form.fields else None,
                                errors,
                            )
                    else:
                        execution_form.add_error(None, error)
                else:
                    if not execution_form.cleaned_data["preview"]:
                        messages.success(
                            request, gettext("Add-on run has been scheduled.")
                        )
                        return redirect(self.get_success_url())
            # Keep execution submissions independent of the settings form.
            form = obj.addon.get_settings_form(request.user)
            return self.render_to_response(
                self.get_context_data(
                    form=form,
                    execution_form=execution_form,
                    preview_result=json.dumps(
                        preview_result, indent=2, ensure_ascii=False
                    )
                    if preview_result is not None
                    else None,
                )
            )
        if "run" in request.POST:
            return self.trigger_manual_run(request)
        if not obj.addon.has_settings():
            return redirect(self.get_success_url())
        return super().post(request, *args, **kwargs)

    def delete_addon(self):
        target = self.object.component or self.object.category or self.object.project
        self.object.delete()
        if target is None:
            return redirect("manage-addons")
        return redirect("addons", path=target.get_url_path())

    def submit_configuration(self, submission: Submission):
        self.object = self.get_object()
        if not self.object.is_valid:
            raise Http404
        addon = self.object.addon
        if not addon.verify_configuration:
            raise Http404
        if "delete" in submission.data:
            return self.delete_addon()
        form = addon.get_settings_form(
            self.request.user, data=submission.data, files=submission.files
        )
        if form is None:
            raise Http404
        if form.is_valid():
            self.object = form.save()
        else:
            show_form_errors(self.request, form)
        return redirect(self.get_success_url())


@sensitive_operation("configure-addon")
def submit_addon_configuration(
    request: AuthenticatedHttpRequest, submission: Submission, pk: int
):
    view = AddonDetail()
    view.setup(request, pk=pk)
    return view.submit_configuration(submission)


class AddonAPI(BaseAddonView):
    template_name_suffix = "_api"
    addon_page = "api"

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        if self.object.api_url is None:
            raise Http404
        return result


class AddonLogs(BaseAddonView):
    template_name_suffix = "_logs"
    addon_page = "logs"

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["addon_activity_log"] = get_paginator(
            self.request,
            self.object.get_addon_activity_logs(),
            max_page_limit=25,
        )
        return result


class AddonComponents(BaseAddonView):
    template_name_suffix = "_components"
    addon_page = "components"

    def get_components(self) -> QuerySet[Component]:
        if not self.object.is_valid or (
            self.object.component_id and not self.object.repo_scope
        ):
            raise Http404

        result = self.object.affected_components().filter_access(self.request.user)
        if self.object.category_id or self.object.project_id:
            return result.order().prefetch(alerts=False)
        return result.order_project().prefetch(alerts=False)

    def get_context_data(self, **kwargs):
        if not self.object.is_valid or (
            self.object.component_id and not self.object.repo_scope
        ):
            raise Http404

        result = super().get_context_data(**kwargs)
        components = get_paginator(self.request, self.get_components())
        result["components"] = components
        result["component_rows"] = [
            {
                "component": component,
                "compatible": self.object.addon.can_process(component=component),
            }
            for component in components
        ]
        return result
