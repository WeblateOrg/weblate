# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.contrib.auth.decorators import login_not_required, login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.forms import inlineformset_factory
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.views.generic import DetailView, UpdateView
from social_core.exceptions import AuthAssociationError, SocialAuthBaseException

from weblate.accounts.continuation import (
    Submission,
    sensitive_operation,
    stage_sensitive_submission,
)
from weblate.accounts.forms import InvitedUserForm, UserManageForm
from weblate.accounts.models import TeamAuditLog
from weblate.accounts.utils import (
    has_recent_sensitive_verification,
)
from weblate.auth.audit import audit_team_changes
from weblate.auth.decorators import check_management_access
from weblate.auth.forms import ProjectTeamForm, SitewideTeamForm, WorkspaceTeamForm
from weblate.auth.invitations import address_has_account
from weblate.auth.models import (
    AutoGroup,
    Group,
    Invitation,
    InvitationBlockedAdminError,
    InvitationError,
    InvitationExpiredError,
    InvitationRemovedError,
    InvitationUserMismatchError,
    User,
)
from weblate.auth.utils import prefetch_membership_limit_languages
from weblate.trans.forms import UserAddTeamForm
from weblate.trans.util import redirect_next, redirect_param
from weblate.utils import messages
from weblate.utils.ratelimit import session_ratelimit_post
from weblate.utils.views import get_paginator, show_form_errors
from weblate.wladmin.forms import ChangedCharField

if TYPE_CHECKING:
    from typing import Any

    from django.forms.models import BaseInlineFormSet
    from django.http import HttpRequest, HttpResponse, HttpResponseBase

    from weblate.auth.models import (
        AuthenticatedHttpRequest,
    )


@login_required
def team_audit(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Expose team details only within the viewer's administrative scopes."""
    user = request.user
    if not user.is_superuser and not (
        user.accessible_managed_projects.exists()
        or user.workspaces_with_perm("workspace.edit_members").exists()
    ):
        raise PermissionDenied
    entries = TeamAuditLog.objects.for_user(user).select_related(
        "actor", "project", "workspace"
    )
    if project := request.GET.get("project"):
        entries = entries.filter(project__slug=project)
    if team := request.GET.get("team"):
        try:
            team_id = int(team)
        except ValueError:
            entries = entries.none()
        else:
            entries = entries.filter(team_id=team_id)
    return render(
        request,
        "auth/team-audit.html",
        {
            "entries": get_paginator(request, entries),
            "title": gettext("Team audit log"),
        },
    )


@login_required
def team_audit_detail(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    entry = get_object_or_404(
        TeamAuditLog.objects.for_user(request.user).select_related(
            "actor", "project", "workspace"
        ),
        pk=pk,
    )
    return render(
        request,
        "auth/team-audit-detail.html",
        {"entry": entry, "title": gettext("Team audit entry")},
    )


class TeamUpdateView(UpdateView):
    model = Group
    template_name = "auth/team.html"
    request: AuthenticatedHttpRequest

    auto_formset: type[BaseInlineFormSet] = inlineformset_factory(
        Group,
        AutoGroup,
        fields=("match",),
        extra=0,
        field_classes={"match": ChangedCharField},
    )

    def get_form_class(self):
        if self.object.defining_project:
            return ProjectTeamForm
        if self.object.defining_workspace:
            return WorkspaceTeamForm
        return SitewideTeamForm

    def get_form(self, form_class=None):
        if not self.request.user.has_perm("meta:team.edit", self.object):
            return None
        if (
            self.object.defining_project is None
            and self.object.defining_workspace is None
        ):
            check_management_access(self.request, "group.edit")
        return super().get_form(form_class)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.object.defining_project:
            kwargs["project"] = self.object.defining_project
        if self.object.defining_workspace:
            kwargs["workspace"] = self.object.defining_workspace
        if self.submission is not None:
            kwargs["data"] = self.submission.data
            kwargs["files"] = self.submission.files
        return kwargs

    submission: Submission | None = None

    def get_object(self, queryset=None):
        result = super().get_object(queryset=queryset)
        user = self.request.user

        if user.is_anonymous:
            raise PermissionDenied

        if (
            not user.has_perm("meta:team.edit", result)
            and not user.has_perm("meta:team.users", result)
            and not user.groups.filter(pk=result.pk).exists()
        ):
            raise PermissionDenied

        return result

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        result = super().get_context_data(**kwargs)
        user = self.request.user
        if (
            self.object.defining_project_id is None
            and self.object.defining_workspace_id is None
            and user.has_perm("management.use")
            and (user.has_perm("group.view") or user.has_perm("group.edit"))
        ):
            result["management_page"] = "manage-teams"
        result["filter_inaccessible_team_scope"] = not (
            user.has_perm("meta:team.edit", self.object)
            or user.has_perm("group.view")
            or user.has_perm("group.edit")
        )
        result["can_view_team_audit"] = (
            user.is_superuser
            or (
                self.object.defining_project_id is not None
                and user.has_perm("project.edit", self.object.defining_project)
            )
            or (
                self.object.defining_workspace_id is not None
                and user.has_perm(
                    "workspace.edit_members", self.object.defining_workspace
                )
            )
        )
        if result["can_view_team_audit"]:
            result["team_audit_entries"] = get_paginator(
                self.request,
                TeamAuditLog.objects.for_user(user)
                .filter(team=self.object)
                .select_related("actor", "project", "workspace"),
            )

        if "auto_formset" not in result:
            result["auto_formset"] = self.auto_formset(instance=self.object)

        if self.request.user.has_perm("meta:team.users", self.object):
            users = get_paginator(
                self.request,
                self.object.user_set.filter(is_active=True, is_bot=False).order(),
            )
            memberships = {
                membership.user_id: membership
                for membership in self.object.memberships.filter(
                    user__in=users.object_list
                ).prefetch_related(prefetch_membership_limit_languages())
            }
            for user in users:
                user.team_membership = memberships.get(user.id)
            result["users"] = users
            result["add_user_form"] = UserAddTeamForm(team=self.object)
            result["admins"] = self.object.admins.all()

        return result

    def handle_add_user(self, request: AuthenticatedHttpRequest, data):
        form = UserAddTeamForm(data, team=self.object)
        if form.is_valid():
            user = form.cleaned_data["user"]
            had_membership = user.team_memberships.filter(group=self.object).exists()
            if form.cleaned_data["make_admin"]:
                self.object.admins.add(user)
            else:
                self.object.admins.remove(user)
            user.add_team(request, self.object)
            # The inline admin toggle links submit add_user=1 without the add-user
            # form fields, so they should not alter existing language limits.
            should_update_limit_languages = (
                data.get("add_user") != "1" or "limit_languages" in data
            )
            if should_update_limit_languages:
                user.team_memberships.get(group=self.object).set_limit_languages(
                    form.cleaned_data["limit_languages"],
                    request,
                    audit=had_membership,
                )
        else:
            show_form_errors(request, form)
        return HttpResponseRedirect(self.get_success_url())

    def handle_remove_user(self, request: AuthenticatedHttpRequest, data):
        form = UserManageForm(data)
        if form.is_valid():
            user = form.cleaned_data["user"]
            # Membership changes belong on the management page, which requires
            # user.edit and refuses to leave a site-wide token with no teams.
            if user.is_site_api_token_bot:
                messages.error(
                    request,
                    gettext(
                        "Site-wide API tokens can only be changed from the "
                        "management interface."
                    ),
                )
            else:
                user.remove_team(request, self.object)
        else:
            show_form_errors(request, form)
        return HttpResponseRedirect(self.get_success_url())

    def handle_delete(self, request: AuthenticatedHttpRequest, data):
        if self.object.defining_project:
            fallback = f"{reverse('manage-access', kwargs={'project': self.object.defining_project.slug})}#teams"
        elif self.object.defining_workspace:
            fallback = reverse(
                "workspace-access", kwargs={"pk": self.object.defining_workspace.pk}
            )
        elif request.user.is_superuser:
            fallback = reverse("manage-teams")
        else:
            fallback = f"{reverse('manage_access')}#teams"
        if self.object.internal and not self.object.defining_project:
            messages.error(request, gettext("Cannot remove built-in team!"))
        else:
            self.object.delete()
        return redirect_next(data.get("next"), fallback)

    # pylint: disable=arguments-differ
    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        if not isinstance(request.user, User):
            raise PermissionDenied
        authenticated_request = cast("AuthenticatedHttpRequest", request)
        return self.submit(authenticated_request, Submission(request.POST, request.GET))

    @transaction.atomic
    def submit(self, request: AuthenticatedHttpRequest, submission: Submission):
        self.object = self.get_object()
        self.submission = submission
        data = submission.data
        if (
            self.object.defining_project is None
            and self.object.defining_workspace is None
            and request.user.has_perm("group.edit")
        ):
            check_management_access(request, "group.edit")
        members = request.user.has_perm("meta:team.users", self.object)
        form = None
        if not (members and ("add_user" in data or "remove_user" in data)):
            form = self.get_form()
            if form is None:
                raise PermissionDenied
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(
                request, "edit-team", request.path, team_id=self.object.pk
            )
        with audit_team_changes(self.object, request.user, request):
            if members and "add_user" in data:
                return self.handle_add_user(request, data)
            if members and "remove_user" in data:
                return self.handle_remove_user(request, data)
            if form is None:
                raise PermissionDenied
            if "delete" in data:
                return self.handle_delete(request, data)
            formset = self.auto_formset(instance=self.object, data=data)
            if form.is_valid() and formset.is_valid():
                try:
                    with transaction.atomic():
                        formset.save()
                        return self.form_valid(form)
                except ValidationError as error:
                    form.add_error(None, error)
            return self.form_invalid(form, formset)

    # pylint: disable=arguments-differ
    def form_invalid(self, form, formset):
        """If the form is invalid, render the invalid form."""
        return self.render_to_response(
            self.get_context_data(form=form, auto_formset=formset)
        )


@sensitive_operation("edit-team")
def submit_team(
    request: AuthenticatedHttpRequest, submission: Submission, team_id: int
):
    view = TeamUpdateView()
    view.setup(request, pk=team_id)
    return view.submit(request, submission)


INVITATION_SIGNUP_SESSION = "local_password_invitation"


@method_decorator([login_not_required, never_cache], name="dispatch")
class InvitationView(DetailView):
    model = Invitation

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["local_password_signup"] = self.object.allow_local_password
        context["invitation_matches_user"] = (
            self.request.user.is_authenticated
            and self.object.matches_user(self.request.user)
        )
        return context

    def validate_invitation(
        self, request: AuthenticatedHttpRequest
    ) -> HttpResponse | None:
        if self.object.is_expired():
            request.session.pop("invitation_link", None)
            messages.error(request, gettext("This invitation has expired."))
            if request.user.is_authenticated:
                return redirect_param("profile", "#account")
            return redirect("register")

        if request.user.is_authenticated:
            request.session.pop("invitation_link", None)
            if not self.object.matches_user(request.user):
                messages.error(
                    request,
                    gettext(
                        "This invitation can be accepted only by the e-mail address "
                        "chosen by the inviter; it can't be used by your account."
                    ),
                )
                return redirect_param("profile", "#account")
            return None

        if self.object.user:
            request.session.pop("invitation_link", None)
            return None

        # When inviting new user go through registration.
        request.session["invitation_link"] = str(self.object.pk)
        return redirect("register")

    def get(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> HttpResponse:
        self.object = self.get_object()
        if self.object.allow_local_password:
            if request.user.is_authenticated:
                raise PermissionDenied
            if (
                not self.object.permits_local_password_signup
                or self.object.is_expired()
            ):
                raise Http404
            response = self.render_to_response(
                self.get_context_data(object=self.object)
            )
            response["Referrer-Policy"] = "no-referrer"
            return response
        validation_result = self.validate_invitation(request)
        if validation_result is not None:
            return validation_result
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def handle_admin_action(
        self, request: AuthenticatedHttpRequest, action: str
    ) -> HttpResponse:
        invitation = self.object
        user = request.user
        project = invitation.group.defining_project
        workspace = invitation.group.defining_workspace
        # Permission check
        if project:
            allowed = user.has_perm("project.permissions", project)
        elif workspace:
            allowed = user.has_perm("workspace.edit_members", workspace)
        else:
            check_management_access(request, "user.edit")
            allowed = True
        if not allowed:
            raise PermissionDenied

        if action == "remove" and not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(
                request, "remove-invitation", request.path, invitation_id=invitation.pk
            )

        # Perform admin action
        if action == "resend":
            invitation.send_email()
            messages.success(request, gettext("User invitation e-mail was sent."))
        elif invitation.revoke():
            messages.success(request, gettext("User invitation was removed."))
        else:
            messages.error(
                request,
                gettext("This invitation was already accepted or removed."),
            )

        # Redirect
        if project:
            return redirect("manage-access", project=project.slug)
        if workspace:
            return redirect(workspace)
        return redirect("manage-users")

    def post(self, request: AuthenticatedHttpRequest, **kwargs) -> HttpResponse:
        self.object = invitation = self.get_object()
        user = request.user

        # Handle admin actions first
        action = request.POST.get("action", "")
        if action in {"resend", "remove"}:
            return self.handle_admin_action(request, action)

        if action == "accept-local-password":
            if user.is_authenticated:
                raise PermissionDenied
            if not invitation.permits_local_password_signup or invitation.is_expired():
                raise Http404
            request.session.pop("invitation_link", None)
            request.session.cycle_key()
            request.session[INVITATION_SIGNUP_SESSION] = str(invitation.pk)
            response = redirect("invitation-password")
            response["Referrer-Policy"] = "no-referrer"
            return response

        # Check if invitation can be accepted
        if not user.is_authenticated:
            raise PermissionDenied

        # Check if this is for us
        validation_result = self.validate_invitation(request)
        if validation_result is not None:
            return validation_result

        # Accept invitation
        try:
            invitation.accept(request, user)
        except InvitationExpiredError:
            messages.error(request, gettext("This invitation has expired."))
            return redirect_param("profile", "#account")
        except InvitationBlockedAdminError:
            messages.error(
                request,
                gettext("Remove the project block before accepting this invitation."),
            )
            return redirect_param("profile", "#account")
        except (InvitationRemovedError, InvitationUserMismatchError) as error:
            raise Http404 from error

        if invitation.group.defining_project:
            return redirect(invitation.group.defining_project)
        if invitation.group.defining_workspace:
            return redirect(invitation.group.defining_workspace)
        return redirect("home")


@login_not_required
@never_cache
@require_http_methods(["GET", "POST"])
@session_ratelimit_post("registration", logout_user=False)
def invitation_password(request: AuthenticatedHttpRequest) -> HttpResponseBase:
    if request.user.is_authenticated:
        raise PermissionDenied

    invitation_id = request.session.get(INVITATION_SIGNUP_SESSION)
    invitation = (
        Invitation.objects.select_related("group").filter(pk=invitation_id).first()
        if invitation_id
        else None
    )
    if (
        invitation is None
        or not invitation.permits_local_password_signup
        or invitation.is_expired()
        or address_has_account(invitation.email)
    ):
        request.session.pop(INVITATION_SIGNUP_SESSION, None)
        raise Http404

    form = InvitedUserForm(
        request.POST if request.method == "POST" else None,
        initial={"username": invitation.username, "full_name": invitation.full_name},
    )
    if request.method == "POST" and form.is_valid():
        from weblate.accounts.views import (  # ruff: ignore[import-outside-top-level]
            handle_auth_error,
            register_invited_superuser,
        )

        try:
            response = register_invited_superuser(
                request, invitation, **form.cleaned_data
            )
        except InvitationError as error:
            request.session.pop(INVITATION_SIGNUP_SESSION, None)
            raise Http404 from error
        except (SocialAuthBaseException, ValidationError) as error:
            if (
                not isinstance(error, AuthAssociationError)
                or error.code != "username_in_use"
            ):
                return handle_auth_error(request, "email", error)
            form.add_error(
                "username",
                gettext("This username is already taken. Please pick something else."),
            )
        else:
            request.session.pop(INVITATION_SIGNUP_SESSION, None)
            return response

    return render(
        request,
        "weblate_auth/invitation_password.html",
        {
            "form": form,
            "invited_email": invitation.email,
            "title": gettext("Create account"),
        },
    )


@sensitive_operation("remove-invitation")
def submit_invitation_removal(
    request: AuthenticatedHttpRequest, _submission: Submission, invitation_id: int
):
    view = InvitationView()
    view.setup(request)
    view.object = get_object_or_404(Invitation, pk=invitation_id)
    return view.handle_admin_action(request, "remove")


def accept_invitation(
    request: AuthenticatedHttpRequest | None, invitation: Invitation, user: User | None
) -> None:
    if user is None:
        user = invitation.user
    if user is None:
        raise Http404

    try:
        invitation.accept(request, user)
    except InvitationExpiredError as error:
        messages.error(request, gettext("This invitation has expired."))
        raise Http404 from error
    except InvitationBlockedAdminError as error:
        messages.error(
            request,
            gettext("Remove the project block before accepting this invitation."),
        )
        raise Http404 from error
    except (InvitationRemovedError, InvitationUserMismatchError) as error:
        raise Http404 from error

    messages.success(
        request, gettext("Accepted invitation to the %s team.") % invitation.group
    )
