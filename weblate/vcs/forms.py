# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from urllib.parse import urlparse

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Layout
from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy

from weblate.utils.requests import validate_request_url
from weblate.utils.validators import WeblateServiceURLValidator
from weblate.vcs.github import (
    GITHUB_APP_NAME_MAX_LENGTH,
    normalize_github_app_hostname,
)
from weblate.vcs.gitlab import network_policy
from weblate.workspaces.models import WORKSPACE_NAME_LENGTH

if TYPE_CHECKING:
    from collections.abc import Iterable

    from weblate.trans.models import Project
    from weblate.workspaces.models import Workspace


def clean_github_app_hostname(value: str) -> str:
    hostname = normalize_github_app_hostname(value.strip())
    candidate_url = f"https://{hostname}/"
    try:
        WeblateServiceURLValidator()(candidate_url)
        parsed = urlparse(candidate_url)
        port = parsed.port
    except (ValidationError, ValueError) as error:
        raise ValidationError(gettext("Enter a valid GitHub host.")) from error

    if (
        parsed.username
        or parsed.password
        or port is not None
        or not parsed.hostname
        or parsed.path != "/"
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValidationError(gettext("Enter a valid GitHub host."))

    return hostname


class GitHubAppSetupCallbackForm(forms.Form):
    installation_id = forms.IntegerField(min_value=1)
    code = forms.CharField()

    def clean_installation_id(self) -> str:
        return str(self.cleaned_data["installation_id"])


class GitHubAppRecoveryForm(forms.Form):
    workspace = forms.ChoiceField(label=gettext_lazy("Workspace"))
    host = forms.ChoiceField(label=gettext_lazy("GitHub host"))

    def __init__(
        self, *args, workspaces: Iterable[Workspace], hosts: Iterable[str], **kwargs
    ) -> None:
        super().__init__(*args, **kwargs)
        for name, choices in (
            (
                "workspace",
                [
                    (str(workspace.pk), workspace.display_name)
                    for workspace in workspaces
                ],
            ),
            ("host", [(host, host) for host in hosts]),
        ):
            field = cast("forms.ChoiceField", self.fields[name])
            field.choices = (
                choices if len(choices) == 1 else [("", "---------"), *choices]
            )


class GitHubAppMigrationForm(forms.Form):
    components = forms.MultipleChoiceField(
        label=gettext_lazy("Components to migrate"),
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
        error_messages={
            "required": gettext_lazy("Select at least one component to migrate."),
        },
    )

    def __init__(
        self,
        *args,
        component_choices: Iterable[tuple[str, str]],
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        field = cast("forms.MultipleChoiceField", self.fields["components"])
        field.choices = component_choices


class GitHubAppWorkspaceMoveForm(forms.Form):
    projects = forms.MultipleChoiceField(
        label=gettext_lazy("Projects to move"),
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )
    destination = forms.ChoiceField(
        label=gettext_lazy("Create workspaces"),
        choices=(
            ("separate", gettext_lazy("One workspace per project")),
            ("shared", gettext_lazy("One shared workspace")),
        ),
        initial="separate",
        widget=forms.RadioSelect,
    )
    name = forms.CharField(
        label=gettext_lazy("Shared workspace name"),
        max_length=WORKSPACE_NAME_LENGTH,
        required=False,
        help_text=gettext_lazy("Required when creating a shared workspace."),
    )

    def __init__(self, *args, projects: Iterable[Project], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        field = cast("forms.MultipleChoiceField", self.fields["projects"])
        field.choices = [
            (str(project.pk), f"{project.name} ({project.slug})")
            for project in projects
        ]

    def clean(self) -> dict:
        cleaned_data = super().clean() or {}
        if cleaned_data.get("destination") == "shared" and not cleaned_data.get("name"):
            self.add_error("name", gettext("Enter a name for the shared workspace."))
        return cleaned_data


class GitHubAppRegisterCallbackForm(forms.Form):
    code = forms.CharField()


class GitHubAppRegisterForm(forms.Form):
    host = forms.CharField(
        label=gettext_lazy("GitHub host"),
        help_text=gettext_lazy(
            "Use github.com for GitHub.com, or the web hostname for GitHub "
            "Enterprise Server."
        ),
        widget=forms.TextInput(attrs={"placeholder": "github.com"}),
    )
    org = forms.CharField(
        label=gettext_lazy("Organization (optional)"),
        required=False,
        help_text=gettext_lazy(
            "Enter a GitHub organization slug to register the App under that "
            "organization instead of your personal account."
        ),
        widget=forms.TextInput(
            attrs={
                "placeholder": gettext_lazy(
                    "Leave blank to register on your personal account"
                )
            }
        ),
    )
    name = forms.CharField(
        label=gettext_lazy("App name"),
        help_text=gettext_lazy(
            "GitHub App names must be unique and at most %(limit)s characters. "
            "You will still be able to change the name on GitHub before confirming."
        )
        % {"limit": GITHUB_APP_NAME_MAX_LENGTH},
        widget=forms.TextInput(attrs={"maxlength": GITHUB_APP_NAME_MAX_LENGTH}),
    )
    public = forms.BooleanField(
        label=gettext_lazy("Public (any GitHub account can install it)"),
        required=False,
        help_text=gettext_lazy(
            "Required to install the App on more than one user or organization. "
            "Public here only means the App is not restricted to its owner; it "
            "does not list the App on the GitHub Marketplace."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("auto_id", "register-%s")
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.label_class = "col-sm-3"
        self.helper.field_class = "col-sm-9"
        self.helper.form_class = "form-horizontal"
        self.helper.layout = Layout("host", "org", "name", "public")

    def clean_host(self) -> str:
        return clean_github_app_hostname(self.cleaned_data["host"])

    def clean_name(self) -> str:
        name = self.cleaned_data["name"].strip()
        # GitHub rejects App names longer than 34 characters; truncate so we
        # never build a manifest GitHub will refuse.
        return name[:GITHUB_APP_NAME_MAX_LENGTH]


class GitLabRegistrationForm(forms.Form):
    hostname = forms.CharField(
        label=gettext_lazy("GitLab host"), initial="gitlab.com", max_length=255
    )
    client_id = forms.CharField(label=gettext_lazy("Application ID"), max_length=255)
    client_secret = forms.CharField(
        label=gettext_lazy("Secret"), widget=forms.PasswordInput
    )

    def clean_hostname(self) -> str:
        host = self.cleaned_data["hostname"].lower().removesuffix(".")
        url = f"https://{host}/"
        try:
            WeblateServiceURLValidator()(url)
            hostname = urlparse(url).hostname
        except (ValidationError, ValueError) as error:
            raise ValidationError(gettext("Enter a valid GitLab host.")) from error
        if hostname != host:
            raise ValidationError(gettext("Enter a valid GitLab host."))
        validate_request_url(url, **network_policy())
        return host
