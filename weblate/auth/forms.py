# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from crispy_forms.helper import FormHelper
from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy, ngettext

from weblate.accounts.forms import UniqueEmailMixin
from weblate.accounts.models import VerifiedEmail
from weblate.auth.data import SELECTION_ALL, SELECTION_COMPONENT_LIST, SELECTION_MANUAL
from weblate.auth.invitations import address_has_account, create_team_invitation
from weblate.auth.models import (
    Group,
    Invitation,
    Role,
    User,
)
from weblate.auth.utils import validate_team_assignable_user
from weblate.lang.forms import LimitLanguagesField, get_language_code_choices
from weblate.utils import messages
from weblate.utils.email import email_key, email_key_expression
from weblate.utils.forms import (
    EmailField,
    SortedSelectMultiple,
    UserField,
    WeblateDateInput,
)

if TYPE_CHECKING:
    from weblate.auth.models import (
        AuthenticatedHttpRequest,
    )
    from weblate.workspaces.models import Workspace


@dataclass
class BulkInviteResult:
    created: int
    skipped: list[str]


MAX_SKIPPED_DETAILS = 10


def summarize_skipped_details(skipped: list[str]) -> str:
    if len(skipped) <= MAX_SKIPPED_DETAILS:
        return "; ".join(skipped)

    remaining = len(skipped) - MAX_SKIPPED_DETAILS
    return gettext("%(details)s; and %(count)d more") % {
        "details": "; ".join(skipped[:MAX_SKIPPED_DETAILS]),
        "count": remaining,
    }


def lookup_invited_user(email: str) -> User | None:
    users = User.objects.filter(
        email__iexact=email,
        is_active=True,
        is_bot=False,
    )
    user = users.first()
    if user is not None:
        return user

    try:
        return (
            User.objects.filter(
                social_auth__verifiedemail__email__iexact=email,
                is_active=True,
                is_bot=False,
            )
            .distinct()
            .get()
        )
    except (User.DoesNotExist, User.MultipleObjectsReturned):
        return None


def bulk_lookup_invited_users(emails: list[str]) -> dict[str, User | None]:
    """Resolve invited users for a batch of e-mail addresses."""
    if not emails:
        return {}

    normalized_emails = {email_key(email) for email in emails}
    direct_matches: dict[str, User] = {}

    for user in (
        User.objects.filter(
            is_active=True,
            is_bot=False,
        )
        .annotate(normalized_email=email_key_expression("email"))
        .filter(normalized_email__in=normalized_emails)
        .order_by("pk")
    ):
        if user.email is not None:
            direct_matches.setdefault(email_key(user.email), user)

    resolved_matches: dict[str, User | None] = {
        email: direct_matches.get(email) for email in normalized_emails
    }
    unresolved_emails = [
        email for email in normalized_emails if resolved_matches[email] is None
    ]
    if not unresolved_emails:
        return resolved_matches

    verified_matches: dict[str, dict[int, User]] = {
        email: {} for email in unresolved_emails
    }
    for verified in (
        VerifiedEmail.objects.filter(
            social__user__is_active=True,
            social__user__is_bot=False,
        )
        .annotate(normalized_email=email_key_expression("email"))
        .filter(normalized_email__in=unresolved_emails)
        .select_related("social__user")
        .order_by("social__user__pk", "pk")
    ):
        verified_matches[verified.normalized_email].setdefault(
            verified.social.user_id, verified.social.user
        )

    for email, users in verified_matches.items():
        if len(users) == 1:
            resolved_matches[email] = next(iter(users.values()))

    return resolved_matches


def bulk_existing_invitations(
    group: Group, emails: list[str], users: list[User]
) -> tuple[set[str], set[int]]:
    """Return pending invitation matches for the batch."""
    if not emails:
        return set(), set()

    normalized_emails = {email_key(email) for email in emails}
    query = Invitation.objects.filter(group=group).annotate(
        normalized_email=email_key_expression("email")
    )
    if users:
        query = query.filter(
            Q(normalized_email__in=normalized_emails) | Q(user__in=users)
        )
    else:
        query = query.filter(normalized_email__in=normalized_emails)

    existing_email_matches: set[str] = set()
    existing_user_matches: set[int] = set()
    for invitation in query:
        if invitation.email:
            existing_email_matches.add(email_key(invitation.email))
        if invitation.user_id is not None:
            existing_user_matches.add(invitation.user_id)

    return existing_email_matches, existing_user_matches


def create_invitation(
    request: AuthenticatedHttpRequest,
    *,
    group: Group,
    project=None,
    email: str = "",
    user: User | None = None,
    username: str = "",
    full_name: str = "",
    is_superuser: bool = False,
    allow_local_password: bool = False,
    limit_languages=None,
    success_message: bool = True,
) -> Invitation:
    author = request.user
    resolved_user = user
    resolved_email = email

    if resolved_email and resolved_user is None and not allow_local_password:
        resolved_user = lookup_invited_user(resolved_email)
    if resolved_user is not None:
        resolved_email = ""

    invitation = create_team_invitation(
        author=author,
        request=request,
        group=group,
        project=project,
        user=resolved_user,
        email=resolved_email,
        username=username,
        full_name=full_name,
        is_superuser=is_superuser,
        allow_local_password=allow_local_password,
        limit_languages=limit_languages,
    )
    if success_message:
        messages.success(request, gettext("User invitation e-mail was sent."))

    return invitation


class BaseInviteForm:
    support_limit_languages = False

    def setup_group_field(self, project) -> None:
        self.project = project
        if project:
            self.fields["group"].queryset = project.defined_groups.select_related(
                "defining_project", "defining_workspace"
            ).order()
        else:
            self.fields["group"].queryset = (
                Group.objects.filter(defining_project=None, defining_workspace=None)
                .select_related("defining_project", "defining_workspace")
                .order()
            )
        if project and self.support_limit_languages:
            languages = project.languages
            self.fields["limit_languages"] = LimitLanguagesField(
                languages,
                language_choices=get_language_code_choices(languages),
            )

    def get_limit_languages(self):
        if "limit_languages" not in self.fields:
            return None
        return self.cleaned_data["limit_languages"]


class InviteUserForm(BaseInviteForm, forms.ModelForm):
    support_limit_languages = True
    user_selected = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = Invitation
        fields = ("user", "group")
        field_classes = {"user": UserField}  # ruff: ignore[mutable-class-default]

    def __init__(
        self,
        data=None,
        files=None,
        project=None,
        **kwargs,
    ) -> None:
        super().__init__(data=data, files=files, **kwargs)
        self.setup_group_field(project)
        if "user" in self.fields:
            cast("UserField", self.fields["user"]).allow_email = (
                self.data.get("user_selected") != "1"
            )
        else:
            self.fields.pop("user_selected", None)
        for field in ("user", "email"):
            if field in self.fields:
                self.fields[field].required = True

    def clean_user(self) -> User | None:
        user = self.cleaned_data.get("user")
        if user is not None:
            validate_team_assignable_user(user)
        return user

    # pylint: disable-next=arguments-renamed
    def save(self, request: AuthenticatedHttpRequest, commit: bool = True) -> None:
        if not commit:
            self.instance.author = request.user
            super().save(commit=commit)
            return

        create_invitation(
            request,
            group=self.cleaned_data["group"],
            project=self.project,
            email=self.cleaned_data.get("email", ""),
            user=self.cleaned_data.get("user"),
            username=self.cleaned_data.get("username", ""),
            full_name=self.cleaned_data.get("full_name", ""),
            is_superuser=self.cleaned_data.get("is_superuser", False),
            allow_local_password=self.cleaned_data.get("allow_local_password", False),
            limit_languages=self.get_limit_languages(),
        )
        return


class InviteEmailForm(InviteUserForm, UniqueEmailMixin):
    class Meta:
        model = Invitation
        fields = ("email", "username", "full_name", "group")


class AdminInviteUserForm(InviteUserForm):
    class Meta:
        model = Invitation
        fields = (
            "email",
            "username",
            "full_name",
            "group",
            "is_superuser",
            "allow_local_password",
        )

    def clean(self):
        super().clean()
        data = self.cleaned_data
        if data.get("allow_local_password"):
            if not data.get("is_superuser"):
                self.add_error(
                    "allow_local_password",
                    gettext("Local password setup requires superuser status."),
                )
            elif (email := data.get("email")) and address_has_account(email):
                self.add_error(
                    "allow_local_password",
                    gettext("Local password setup is only available for new accounts."),
                )
        return data


class BulkInviteForm(BaseInviteForm, forms.Form):
    support_limit_languages = True

    group = forms.ModelChoiceField(
        queryset=Group.objects.none(),
        label=gettext_lazy("Team"),
    )
    emails = forms.CharField(
        label=gettext_lazy("E-mail addresses"),
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text=gettext_lazy(
            "Enter one or more e-mail addresses separated by whitespace."
        ),
    )

    def __init__(
        self,
        data=None,
        files=None,
        project=None,
        **kwargs,
    ) -> None:
        super().__init__(data=data, files=files, **kwargs)
        self.setup_group_field(project)

    def get_invitation_kwargs(self) -> dict[str, object]:
        return {}

    def get_tokens(self) -> list[str]:
        return [
            token
            for token in re.split(r"\s+", self.cleaned_data["emails"].strip())
            if token
        ]

    def save(self, request: AuthenticatedHttpRequest) -> BulkInviteResult:
        email_field = EmailField()
        group = self.cleaned_data["group"]
        limit_languages = self.get_limit_languages()
        seen: set[str] = set()
        created = 0
        skipped: list[str] = []
        valid_emails: list[str] = []
        email_tokens: list[tuple[str, str]] = []

        for token in self.get_tokens():
            normalized = email_key(token)
            if normalized in seen:
                skipped.append(
                    gettext("%(email)s: duplicate address in the submission")
                    % {"email": token}
                )
                continue
            seen.add(normalized)

            try:
                email = email_field.clean(token)
            except ValidationError as error:
                skipped.append(
                    gettext("%(email)s: %(error)s")
                    % {
                        "email": token,
                        "error": error.messages[0],
                    }
                )
                continue

            valid_emails.append(email)
            email_tokens.append((token, email))

        invited_users = bulk_lookup_invited_users(valid_emails)
        existing_email_matches, existing_user_matches = bulk_existing_invitations(
            group,
            valid_emails,
            [user for user in invited_users.values() if user is not None],
        )

        for _token, email in email_tokens:
            invited_user = invited_users[email_key(email)]
            if email_key(email) in existing_email_matches or (
                invited_user is not None and invited_user.pk in existing_user_matches
            ):
                skipped.append(
                    gettext("%(email)s: pending invitation already exists")
                    % {"email": email}
                )
                continue

            create_invitation(
                request,
                group=group,
                project=self.project,
                email=email,
                user=invited_user,
                limit_languages=limit_languages,
                success_message=False,
                **self.get_invitation_kwargs(),
            )
            if invited_user is not None:
                existing_user_matches.add(invited_user.pk)
            else:
                existing_email_matches.add(email_key(email))
            created += 1

        if created:
            messages.success(
                request,
                ngettext(
                    "%(count)d invitation e-mail was sent.",
                    "%(count)d invitation e-mails were sent.",
                    created,
                )
                % {"count": created},
            )

        if skipped:
            messages.warning(
                request,
                ngettext(
                    "Skipped %(count)d address: %(details)s",
                    "Skipped %(count)d addresses: %(details)s",
                    len(skipped),
                )
                % {
                    "count": len(skipped),
                    "details": summarize_skipped_details(skipped),
                },
            )

        if not created:
            messages.error(request, gettext("No invitations were created."))

        return BulkInviteResult(created=created, skipped=skipped)


class AdminBulkInviteForm(BulkInviteForm):
    is_superuser = forms.BooleanField(
        label=gettext_lazy("Superuser status"),
        required=False,
        help_text=gettext_lazy("User has all possible permissions."),
    )

    def get_invitation_kwargs(self) -> dict[str, object]:
        return {"is_superuser": self.cleaned_data["is_superuser"]}


class UserEditForm(forms.ModelForm):
    class Meta:
        model = User
        fields = (
            "username",
            "full_name",
            "email",
            "is_superuser",
            "is_active",
            "date_expires",
        )
        widgets = {  # ruff: ignore[mutable-class-default]
            "date_expires": WeblateDateInput(),
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        for name in self.instance.protected_account_fields:
            if name in self.fields:
                self.fields[name].disabled = True


class BaseTeamForm(forms.ModelForm):
    all_languages = forms.BooleanField(
        label=gettext_lazy("All languages"),
        required=False,
        help_text=gettext_lazy(
            "Grants access to all languages, including ones added in the future. "
            "Turn off to choose individual languages below."
        ),
    )

    class Meta:
        model = Group
        widgets = {"languages": SortedSelectMultiple}  # ruff: ignore[mutable-class-default]
        fields: tuple[str, ...] = (
            "name",
            "roles",
            "all_languages",
            "languages",
            "components",
            "enforced_2fa",
        )

    internal_fields = (
        "name",
        "project_selection",
        "language_selection",
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        if "all_languages" in self.fields:
            self.initial.setdefault(
                "all_languages",
                self.instance.pk is not None
                and self.instance.language_selection == SELECTION_ALL,
            )
            self.fields["all_languages"].widget.attrs["data-team-selection-toggle"] = (
                self["languages"].auto_id
            )
            self.fields["languages"].widget.attrs["data-max-options"] = "none"

    def clean(self) -> None:
        super().clean()
        if "all_languages" in self.fields:
            self.cleaned_data["language_selection"] = (
                SELECTION_ALL
                if self.cleaned_data.get("all_languages")
                else SELECTION_MANUAL
            )
        if self.instance.internal:
            for field in self.internal_fields:
                if field in self.cleaned_data and self.cleaned_data[field] != getattr(
                    self.instance, field
                ):
                    error_field = field if field in self.fields else "all_languages"
                    raise ValidationError(
                        {error_field: gettext("Cannot change this on a built-in team.")}
                    )
        if "language_selection" in self.cleaned_data:
            self.instance.language_selection = self.cleaned_data["language_selection"]

    def save(self, commit=True, project=None, workspace: Workspace | None = None):
        if not commit:
            return super().save(commit=commit)
        if project:
            self.instance.defining_project = project
            self.instance.defining_workspace = None
            self.instance.project_selection = SELECTION_MANUAL
        if workspace:
            self.instance.defining_project = None
            self.instance.defining_workspace = workspace
            self.instance.project_selection = SELECTION_MANUAL
            self.instance.language_selection = SELECTION_ALL

        self.instance.save()

        if self.instance.language_selection != SELECTION_MANUAL:
            self.cleaned_data.pop("languages", None)
        if self.instance.project_selection != SELECTION_MANUAL:
            self.cleaned_data.pop("projects", None)
        if self.instance.project_selection != SELECTION_COMPONENT_LIST:
            self.cleaned_data.pop("componentlists", None)
        self._save_m2m()
        if self.instance.project_selection == SELECTION_COMPONENT_LIST:
            self.instance.save()
        if project:
            self.instance.projects.add(project)
        return self.instance


class ProjectTeamForm(BaseTeamForm):
    def __init__(self, project, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.instance.defining_project = project
        self.fields["components"].queryset = project.component_set.order()
        self.fields["roles"].queryset = Role.objects.assignable_to_project_team()

    def save(self, commit=True, project=None, workspace: Workspace | None = None):
        if (
            commit
            and self.instance.pk
            and not self.cleaned_data.get("components")
            and self.instance.components.exclude(
                project_id=self.instance.defining_project_id
            ).exists()
        ):
            # An old out-of-project link still marks this team as component-limited.
            # The form cannot select that component, so keep the link when an
            # unrelated edit would otherwise grant access to the whole project.
            self.cleaned_data.pop("components", None)
        return super().save(commit=commit, project=project, workspace=workspace)


class WorkspaceTeamForm(BaseTeamForm):
    class Meta:
        model = Group
        fields = (
            "name",
            "roles",
            "enforced_2fa",
        )

    internal_fields = ("name",)
    all_languages = None

    def __init__(self, workspace: Workspace, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.fields["roles"].queryset = Role.objects.assignable_to_workspace_team()

    def save(self, commit=True, project=None, workspace: Workspace | None = None):
        return super().save(commit=commit, workspace=workspace or self.workspace)


class SitewideTeamForm(BaseTeamForm):
    class Meta(BaseTeamForm.Meta):
        fields = (
            "name",
            "roles",
            "project_selection",
            "projects",
            "componentlists",
            "all_languages",
            "languages",
            "enforced_2fa",
        )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["project_selection"].widget.attrs["data-team-selection-map"] = (
            json.dumps(
                {
                    self["projects"].auto_id: [SELECTION_MANUAL],
                    self["componentlists"].auto_id: [SELECTION_COMPONENT_LIST],
                }
            )
        )
