# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Field, Fieldset, Layout
from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy

from weblate.trans.forms import (
    SelectChecksField,
    SelectChecksWidget,
    setup_message_setting_site_defaults,
)
from weblate.utils.forms import (
    ContextDiv,
    FieldDocsMixin,
    SearchableSelect,
    SortedSelect,
)
from weblate.workspaces.models import Workspace


class WorkspaceDeleteForm(forms.Form):
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy(
            "Please type in the workspace name to confirm its removal."
        ),
        required=True,
    )

    def __init__(self, workspace: Workspace, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            ContextDiv(
                template="workspaces/delete-workspace.html",
                css_class="form-group",
                context={"object": workspace},
            ),
            Field("confirm"),
        )
        self.helper.form_tag = False

    def clean_confirm(self) -> str:
        confirm = self.cleaned_data["confirm"]
        if confirm != str(self.workspace):
            raise ValidationError(
                gettext("The workspace name does not match the one marked for removal!")
            )
        return confirm


class WorkspaceSearchForm(forms.Form):
    q = forms.CharField(
        label=gettext_lazy("Search"),
        required=False,
        widget=forms.SearchInput(
            attrs={
                "class": "form-control",
                "placeholder": gettext_lazy("Search workspaces"),
                "data-lt-active": "false",
            }
        ),
    )


class WorkspaceSettingsForm(FieldDocsMixin, forms.ModelForm):
    class Meta:
        model = Workspace
        fields = (
            "name",
            "propagation_scope",
            "use_workspace_tm",
            "contribute_workspace_tm",
            "license",
            "agreement",
            "new_lang",
            "language_code_style",
            "secondary_language",
            "check_flags",
            "enforced_checks",
            "commit_message",
            "add_message",
            "delete_message",
            "merge_message",
            "addon_message",
            "pull_message",
        )
        # ruff: ignore[mutable-class-default]
        widgets = {
            "license": SearchableSelect,
            "language_code_style": SortedSelect,
            "secondary_language": SortedSelect,
            "enforced_checks": SelectChecksWidget,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "enforced_checks": SelectChecksField,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.name_managed and not self.instance.name:
            self.fields["name"].required = False
        setup_message_setting_site_defaults(self.fields)
        self._missing_fields: set[str] = set()
        if self.is_bound and self.instance.pk:
            for field_name, field in self.fields.items():
                if field_name not in self.data:
                    self._missing_fields.add(field_name)
                    field.required = False
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(
            "name",
            "propagation_scope",
            Fieldset(
                gettext("Translation memory"),
                "use_workspace_tm",
                "contribute_workspace_tm",
            ),
            Fieldset(
                gettext("Inherited component defaults"),
                "license",
                "agreement",
                "new_lang",
                "language_code_style",
                "secondary_language",
                "check_flags",
                "enforced_checks",
            ),
            Fieldset(
                gettext("Commit messages"),
                "commit_message",
                "add_message",
                "delete_message",
                "merge_message",
                "addon_message",
                "pull_message",
            ),
        )

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data is None:
            return cleaned_data
        for field_name in self._missing_fields:
            cleaned_data[field_name] = getattr(self.instance, field_name)
        return cleaned_data

    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        field_name = getattr(field, "name", "")
        return ("admin/workspaces", f"workspace-{field_name.replace('_', '-')}")
