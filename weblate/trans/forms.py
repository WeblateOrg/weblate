# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import copy
import json
import re
from collections import defaultdict
from collections.abc import Mapping, MutableMapping, Sequence
from datetime import datetime, timedelta
from itertools import chain
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, TypedDict, cast

import jsonschema
from crispy_forms.bootstrap import InlineCheckboxes, InlineRadios, Tab, TabHolder
from crispy_forms.helper import FormHelper
from crispy_forms.layout import Div, Field, Fieldset, Layout
from django import forms
from django.conf import settings
from django.core import signing
from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.core.validators import FileExtensionValidator
from django.db.models import Count, Q
from django.forms import model_to_dict
from django.forms.utils import from_current_timezone
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode
from django.utils.safestring import mark_safe
from django.utils.text import format_lazy, normalize_newlines, slugify
from django.utils.translation import get_language, gettext, gettext_lazy
from translate.storage.html import htmlfile
from translation_finder import DiscoveryResult, discover

from weblate.accounts.forms import BaseTokenCreateForm, UserManageForm
from weblate.accounts.models import AuditLog
from weblate.accounts.visibility import can_view_profile
from weblate.auth.data import PROJECT_BOT
from weblate.auth.models import PROJECT_BOT_USERNAME_PREFIX, Group, TeamMembership, User
from weblate.auth.utils import (
    validate_admin_team_assignment,
    validate_team_assignable_user,
)
from weblate.checks.flags import Flags
from weblate.checks.models import CHECKS
from weblate.checks.utils import highlight_string
from weblate.formats.base import BilingualUpdateMixin
from weblate.formats.models import EXPORTERS, FILE_FORMATS
from weblate.lang.forms import (
    LanguageCodeChoiceField,
    LimitLanguagesField,
    get_language_code_choices,
)
from weblate.lang.models import Language
from weblate.machinery.base import MACHINERY_DEFAULT_THRESHOLD
from weblate.machinery.models import MACHINERY
from weblate.trans.actions import ActionEvents
from weblate.trans.backups import ProjectBackup, format_backup_error
from weblate.trans.bulk import BulkReplacement
from weblate.trans.component_creation import (
    changes_component_sensitive_access,
    get_accessible_repository_link,
    get_component_branches,
    get_creation_projects,
    validate_repository_link,
)
from weblate.trans.defines import (
    BRANCH_LENGTH,
    COMPONENT_NAME_LENGTH,
    FILENAME_LENGTH,
    REPO_LENGTH,
)
from weblate.trans.file_format_params import (
    FILE_FORMATS_PARAMS,
    get_params_for_file_format,
    strip_unused_file_format_params,
)
from weblate.trans.filter import FILTERS
from weblate.trans.inherited_settings import (
    COMPONENT_MESSAGE_SETTINGS,
    INHERITABLE_COMPONENT_FLAGS,
    INHERITABLE_COMPONENT_SETTINGS,
    get_inherit_field_name,
)
from weblate.trans.models import (
    Announcement,
    Category,
    Change,
    CommitPolicyChoices,
    Component,
    Label,
    Project,
    SavedSearch,
    Translation,
    Unit,
    WorkflowSetting,
)
from weblate.trans.models.saved_search import MAX_SAVED_SEARCHES
from weblate.trans.specialchars import RTL_CHARS_DATA, get_special_chars
from weblate.trans.util import (
    check_upload_method_permissions,
    is_repo_link,
    sort_choices,
    sort_unicode,
)
from weblate.trans.validators import (
    MAX_TRANSLATION_ALTERNATIVES,
    validate_changed_text_length,
    validate_check_flags,
    validate_translation_text_length,
    validate_variant_regex,
)
from weblate.trans.workspace_move import (
    PROJECT_MOVE_WORKSPACE_SELECT_LIMIT,
    get_project_move_target_workspaces,
    get_project_workspace_move_error,
)
from weblate.utils.antispam import is_spam
from weblate.utils.files import FileUploadMethod
from weblate.utils.forms import (
    CachedModelMultipleChoiceField,
    ColorWidget,
    ContextDiv,
    EmailField,
    FieldDocsMixin,
    FormFieldGroup,
    InheritedSetting,
    NormalizedNewlineCharField,
    QueryField,
    SearchableSelect,
    SearchField,
    SortedSearchableSelect,
    SortedSelect,
    SortedSelectMultiple,
    UserField,
    WeblateDateInput,
    WorkspaceChoiceField,
)
from weblate.utils.hash import checksum_to_hash, hash_to_checksum
from weblate.utils.html import (
    editable_html_attributes,
    format_html_join_comma,
)
from weblate.utils.ratelimit import check_rate_limit
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
    StringState,
    get_state_label,
)
from weblate.utils.stats import CategoryLanguage, ProjectLanguage, WorkspaceLanguage
from weblate.utils.validators import (
    validate_component_zip_upload_size,
    validate_file_extension,
    validate_project_backup_upload_size,
    validate_translation_upload_size,
)
from weblate.utils.views import get_sort_name
from weblate.vcs.base import RepositoryError
from weblate.vcs.git import GitMergeRequestBase
from weblate.vcs.models import VCS_REGISTRY
from weblate.vcs.params import VCS_PARAMS, strip_unused_vcs_params
from weblate.workspaces.models import Workspace

REPOSITORY_REDIRECT_PROOF_SALT = "weblate.component.repository-redirect"
REPOSITORY_REDIRECT_PROOF_MAX_AGE = 86400

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import QuerySet
    from django.http import QueryDict

    from weblate.accounts.models import Profile
    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.auth.results import PermissionResult
    from weblate.lang.models import LanguageQuerySet
    from weblate.machinery.types import SettingsDict
    from weblate.trans.file_format_params import FileFormatParams
    from weblate.trans.models.translation import NewUnitParams, NewUnitSaveParams
    from weblate.utils.params import BaseParam


def copy_form_data(
    data: Mapping[str, object],
) -> MutableMapping[str, object]:
    """Copy bound form data while retaining mutable multivalue mappings."""
    result = copy.copy(data)
    if isinstance(result, MutableMapping):
        return result
    return dict(result)


def create_repository_redirect_proof(
    request: AuthenticatedHttpRequest,
    data: Mapping[str, Any],
    original_url: str,
    canonical_url: str,
) -> str:
    """Sign repository redirect provenance for the component creation wizard."""
    project = data.get("project")
    return signing.dumps(
        {
            "user": request.user.pk,
            "project": getattr(project, "pk", project),
            "vcs": data.get("vcs"),
            "original": original_url,
            "canonical": canonical_url,
        },
        salt=REPOSITORY_REDIRECT_PROOF_SALT,
        compress=True,
    )


def get_repository_redirect_change(
    request: AuthenticatedHttpRequest,
    data: Mapping[str, Any],
) -> tuple[str, str, str] | None:
    """Verify redirect provenance carried between component creation steps."""
    proof = data.get("repository_redirect_proof")
    if not isinstance(proof, str) or not proof:
        return None
    try:
        details = signing.loads(
            proof,
            salt=REPOSITORY_REDIRECT_PROOF_SALT,
            max_age=REPOSITORY_REDIRECT_PROOF_MAX_AGE,
        )
    except signing.BadSignature:
        return None
    if not isinstance(details, dict):
        return None

    project = data.get("project")
    original_url = details.get("original")
    canonical_url = data.get("repo")
    if (
        details.get("user") != request.user.pk
        or details.get("project") != getattr(project, "pk", project)
        or details.get("vcs") != data.get("vcs")
        or details.get("canonical") != canonical_url
        or not isinstance(original_url, str)
        or not isinstance(canonical_url, str)
        or original_url == canonical_url
    ):
        return None
    return ("repo", original_url, canonical_url)


def clean_integration_component_data(
    form: forms.BaseForm, data: dict[str, Any], *, vcs: str | None = None
) -> bool:
    """Normalize settings owned by integration-backed VCS backends."""
    vcs_backend = VCS_REGISTRY.get(vcs or data.get("vcs", ""))
    if vcs_backend is None:
        return True

    for field in vcs_backend.component_clear_fields:
        if field in data:
            data[field] = ""

    if (
        vcs_backend.component_requires_branch
        and not data.get("branch")
        and not is_repo_link(data.get("repo") or "")
    ):
        form.add_error(
            "branch",
            gettext("Repository branch is required for this integration."),
        )
        return False
    return True


class SiteDefaultField(Protocol):
    site_default: bool
    widget: forms.Widget


BUTTON_TEMPLATE = """
<button type="button" class="btn btn-outline-primary {0}" title="{1}" {2}>{3}</button>
"""
RADIO_TEMPLATE = """
<label class="btn btn-outline-primary {0}" title="{1}">
<input type="radio" name="{2}" value="{3}" {4}/>
{5}
</label>
"""
GROUP_TEMPLATE = """
<div class="btn-group btn-group-sm" {0}>{1}</div>
"""
TOOLBAR_TEMPLATE = """
<div class="btn-toolbar float-end editor-toolbar">{0}</div>
"""
MIN_COST_ESTIMATE_TM_THRESHOLD = 75


class MarkdownTextarea(forms.Textarea):
    template_name = "widgets/markdown_textarea.html"

    def __init__(self, **kwargs) -> None:
        kwargs["attrs"] = {
            "dir": "auto",
            "class": "markdown-editor highlight-editor",
            "data-mode": "markdown",
        }
        super().__init__(**kwargs)


class DateRangeField(forms.CharField):
    """Field for a date range input."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)

    def to_python(self, value):
        """Convert the string input into data range values."""
        value = super().to_python(value)
        if value in self.empty_values:
            return None
        try:
            start, end = value.split(" - ")
            # ruff: ignore[call-datetime-strptime-without-zone]
            start_date = datetime.strptime(start, "%m/%d/%Y").replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            # ruff: ignore[call-datetime-strptime-without-zone]
            end_date = datetime.strptime(end, "%m/%d/%Y").replace(
                hour=23, minute=59, second=59, microsecond=999999
            )
            return {
                "start_date": from_current_timezone(start_date),
                "end_date": from_current_timezone(end_date),
            }
        except ValueError as error:
            raise ValidationError(gettext("Invalid date!")) from error

    def validate(self, value) -> None:
        """Validate the date range values."""
        if self.required:
            super().validate(value)

        if value not in self.empty_values and value["start_date"] > value["end_date"]:
            raise ValidationError(
                gettext("The starting date has to be before the ending date.")
            )

    def clean(self, value):
        """Produce a clean and validated date range values."""
        value = self.to_python(value)
        self.validate(value)
        return value


class ChecksumField(forms.CharField):
    """Field for handling checksum IDs for translation."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["widget"] = forms.HiddenInput
        super().__init__(*args, **kwargs)

    def clean(self, value):
        super().clean(value)
        if not value:
            return None
        try:
            return checksum_to_hash(value)
        except ValueError as error:
            raise ValidationError(gettext("Invalid checksum specified!")) from error


class FlagEditorWidget(forms.TextInput):
    """Text input for interactive flag editor."""

    def __init__(self, attrs=None) -> None:
        attrs = {**(attrs or {})}
        existing = attrs.get("class", "").split()
        if "flag-editor" not in existing:
            existing.append("flag-editor")
        attrs["class"] = " ".join(existing)
        attrs.setdefault("autocomplete", "off")
        attrs.setdefault("autocapitalize", "off")
        attrs.setdefault("spellcheck", "false")
        super().__init__(attrs)

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        # Embed active language in the URL so the browser cache key varies on it
        language = get_language() or ""
        url = reverse("js-flag-choices")
        if language:
            url = f"{url}?{urlencode({'lang': language})}"
        context["widget"]["attrs"].setdefault("data-flag-choices-url", url)
        return context


class FlagField(forms.CharField):
    # ruff: ignore[mutable-class-default]
    default_validators = [validate_check_flags]
    widget = FlagEditorWidget

    def __init__(self, *args, **kwargs) -> None:
        # Force the tag-based editor widget
        kwargs["widget"] = FlagEditorWidget()
        super().__init__(*args, **kwargs)


class PluralTextarea(forms.Textarea):
    """Text-area extension which possibly handles plurals."""

    profile: Profile
    unit: Unit
    edit_source: bool = False

    def __init__(self, *args, **kwargs) -> None:
        self.is_source_plural: Literal[True] | None = None
        super().__init__(*args, **kwargs)

    def get_rtl_toolbar(self, fieldname):
        # Special chars
        chars = format_html_join(
            "\n",
            BUTTON_TEMPLATE,
            (
                (
                    "specialchar",
                    name,
                    format_html(
                        'data-value="{}"',
                        # ruff: ignore[suspicious-mark-safe-usage]
                        mark_safe(
                            value.encode("ascii", "xmlcharrefreplace").decode("ascii")
                        ),
                    ),
                    char,
                )
                for name, char, value in RTL_CHARS_DATA
            ),
        )

        groups = format_html_join(
            "\n",
            GROUP_TEMPLATE,
            [("", chars)],  # Only one group.
        )

        return format_html(TOOLBAR_TEMPLATE, groups)

    def get_rtl_toggle(self, language, fieldname):
        if language.direction != "rtl":
            return ""

        # RTL/LTR switch
        rtl_name = f"rtl-{fieldname}"
        rtl_switch = format_html_join(
            "\n",
            RADIO_TEMPLATE,
            [
                (
                    "direction-toggle active",
                    gettext("Toggle text direction"),
                    rtl_name,
                    "rtl",
                    mark_safe('checked="checked"'),
                    "RTL",
                ),
                (
                    "direction-toggle",
                    gettext("Toggle text direction"),
                    rtl_name,
                    "ltr",
                    "",
                    "LTR",
                ),
            ],
        )
        groups = format_html_join(
            "\n",
            GROUP_TEMPLATE,
            [
                (
                    mark_safe('data-bs-toggle="buttons"'),
                    rtl_switch,
                )
            ],  # Only one group.
        )
        return format_html(TOOLBAR_TEMPLATE, groups)

    def get_toolbar(self, language, fieldname, unit, idx, source):
        """Return toolbar HTML code."""
        profile = self.profile

        # Special chars
        chars = format_html_join(
            "\n",
            BUTTON_TEMPLATE,
            (
                (
                    "specialchar",
                    name,
                    format_html(
                        'data-value="{}" tabindex="-1"',
                        # ruff: ignore[suspicious-mark-safe-usage]
                        mark_safe(
                            value.encode("ascii", "xmlcharrefreplace").decode("ascii")
                        ),
                    ),
                    char,
                )
                for name, char, value in get_special_chars(
                    language, profile.special_chars, unit.effective_source
                )
            ),
        )

        groups = format_html_join(
            "\n",
            GROUP_TEMPLATE,
            [("", chars)],  # Only one group.
        )

        result = format_html(TOOLBAR_TEMPLATE, groups)

        if language.direction == "rtl":
            result = format_html("{}{}", self.get_rtl_toolbar(fieldname), result)

        return result

    @staticmethod
    def get_placeables(
        plurals: Sequence[str], unit: Unit
    ) -> tuple[str, dict[str, str]]:
        placeables_set: set[str] = set()
        html_policies = {}
        for text in plurals:
            tags = {}
            for highlight in highlight_string(text, unit):
                if tag := highlight.html_tag:
                    tags[tag.name] = editable_html_attributes(tag.name)
                else:
                    placeables_set.add(highlight.text)
            html_policies[text] = (
                json.dumps(
                    {
                        "tags": tags,
                        "metadata": htmlfile.TRANSLATABLE_METADATA
                        if "meta" in tags
                        else [],
                    }
                )
                if tags
                else ""
            )
        literals = sorted(placeables_set, key=len, reverse=True)
        return "|".join(map(re.escape, literals)), html_policies

    def render(self, name, value, attrs=None, renderer=None, **kwargs):
        """Render all textareas with correct plural labels."""
        unit = self.unit if isinstance(value, list) else value
        translation = unit.translation
        lang_label = lang = translation.language
        if self.is_source_plural:
            plurals = translation.get_source_plurals()
            values = plurals
        else:
            plurals = unit.get_effective_source_plurals()
            values = unit.get_target_plurals()
        if isinstance(value, list):
            values = [
                value[idx] if idx < len(value) else "" for idx in range(len(values))
            ]
        if "zen-mode" in self.attrs:
            lang_label = format_html(
                '<a class="language" href="{}" tabindex="-1">{}</a>',
                unit.get_absolute_url(),
                lang_label,
            )
        plural = translation.plural
        placeables, html_policies = self.get_placeables(plurals, unit)
        show_plural_labels = len(values) > 1 and not translation.component.is_multivalue

        # Need to add extra class
        attrs["class"] = "translation-editor form-control highlight-editor"
        if "font-monospace" in unit.all_flags:
            attrs["class"] += " font-monospace"
        attrs["lang"] = lang.code
        attrs["dir"] = lang.direction
        attrs["rows"] = 3
        attrs["data-max"] = unit.get_max_length()
        attrs["data-mode"] = unit.edit_mode
        attrs["data-placeables"] = placeables
        if unit.readonly and not self.edit_source:
            attrs["readonly"] = 1

        # Okay we have more strings
        ret = []
        base_id = f"id_{unit.checksum}"
        if self.edit_source:
            base_id += "_source_edit"
        for idx, val in enumerate(values):
            # Generate ID
            fieldname = f"{name}_{idx}"
            fieldid = f"{base_id}_{idx}"
            attrs["id"] = fieldid
            source = plurals[1] if idx and len(plurals) > 1 else plurals[0]

            attrs["data-html-placeables"] = html_policies[source]

            # Render textare
            textarea = super().render(fieldname, val, attrs, renderer, **kwargs)
            # Label for plural
            label = lang_label
            plural_examples = ""
            if show_plural_labels:
                label = format_html("{}, {}", label, plural.get_plural_name(idx))
                plural_examples = plural.format_plural_examples(idx)
            elif translation.component.is_multivalue and idx > 0:
                label = format_html("{}, {}", label, gettext("Alternative translation"))
            ret.append(
                render_to_string(
                    "snippets/editor.html",
                    {
                        "toolbar": self.get_toolbar(lang, fieldid, unit, idx, source),
                        "fieldid": fieldid,
                        "label": label,
                        "show_plural_label": show_plural_labels,
                        "plural_examples": plural_examples,
                        "textarea": textarea,
                        "max_length": attrs["data-max"],
                        "length": len(val),
                        "source_length": len(source),
                        "rtl_toggle": self.get_rtl_toggle(lang, fieldid),
                    },
                )
            )

        # Show plural formula for more strings
        if show_plural_labels:
            ret.append(
                render_to_string(
                    "snippets/plural-formula.html",
                    {"plural": plural, "user": self.profile.user},
                )
            )

        return format_html_join("", "{}", ((v,) for v in ret))

    def value_from_datadict(self, data, files, name):
        """Return processed plurals as a list."""
        ret = []
        max_alternatives = MAX_TRANSLATION_ALTERNATIVES
        if unit := getattr(self, "unit", None):
            stored = (
                unit.get_source_plurals()
                if self.edit_source
                else unit.get_target_plurals()
            )
            max_alternatives = max(max_alternatives, len(stored))
        # Read one extra value so that validation rejects oversized submissions
        # instead of silently discarding their remaining alternatives. Include
        # every stored alternative, even when repository text exceeds the limit.
        for idx in range(max_alternatives + 1):
            fieldname = f"{name}_{idx:d}"
            if fieldname not in data:
                break
            ret.append(data.get(fieldname, ""))
        return [normalize_newlines(r) for r in ret]


class PluralField(forms.CharField):
    """
    Renderer for the plural field.

    The only difference from CharField is that it does not
    enforce the value to be a string.
    """

    def __init__(self, **kwargs) -> None:
        kwargs["label"] = ""
        super().__init__(widget=PluralTextarea, **kwargs)

    def to_python(self, value):
        """Return list of strings as returned by PluralTextarea."""
        return value

    def clean(self, value):
        value = super().clean(value)
        if not value or (self.required and not any(value)):
            raise ValidationError(self.error_messages["required"], code="required")
        return value


class ChecksumForm(forms.Form):
    """Form for handling checksum IDs for translation."""

    unit_id = forms.IntegerField(required=False, min_value=1, widget=forms.HiddenInput)
    checksum = ChecksumField(required=True)

    def __init__(self, unit_set, *args, require_unique: bool = False, **kwargs) -> None:
        self.unit_set = unit_set
        self.require_unique = require_unique
        super().__init__(*args, **kwargs)

    def clean_checksum(self) -> str | None:
        """Validate whether checksum is valid and fetches unit for it."""
        if "checksum" not in self.cleaned_data:
            return None

        unit_set = self.unit_set
        if unit_id := self.cleaned_data.get("unit_id"):
            unit_set = unit_set.filter(pk=unit_id)

        checksum = self.cleaned_data["checksum"]
        units = list(
            unit_set.filter(id_hash=checksum)[: 2 if self.require_unique else 1]
        )
        if not units:
            raise ValidationError(
                gettext("The string you wanted to translate is no longer available.")
            )
        if len(units) > 1:
            raise ValidationError(
                gettext(
                    "The string you wanted to translate could not be identified. Please reopen it and try again."
                )
            )
        self.cleaned_data["unit"] = units[0]
        return checksum


class UnitForm(forms.Form):
    def __init__(self, unit: Unit, *args, **kwargs) -> None:
        self.unit = unit
        super().__init__(*args, **kwargs)


class FuzzyField(forms.BooleanField):
    help_as_icon = True

    def __init__(self, *args, **kwargs) -> None:
        kwargs["label"] = gettext_lazy("Needs editing")
        kwargs["help_text"] = gettext_lazy(
            'Strings are usually marked as "Needs editing" after the source '
            "string is updated, or when marked as such manually."
        )
        super().__init__(*args, **kwargs)
        self.widget.attrs["class"] = "fuzzy_checkbox"


class TranslationForm(UnitForm):
    """Form used for translation of single string."""

    unit_id = forms.IntegerField(required=False, min_value=1, widget=forms.HiddenInput)
    checksum = ChecksumField(required=True)
    contentsum = ChecksumField(required=True)
    translationsum = ChecksumField(required=True)
    initial_state = forms.TypedChoiceField(
        label=gettext_lazy("Review state"),
        choices=StringState.choices,
        coerce=int,
        widget=forms.HiddenInput,
        error_messages={
            "required": gettext_lazy(
                "The original review state is missing. Reload the editor and try again."
            ),
            "invalid_choice": gettext_lazy(
                "The original review state is invalid. Reload the editor and try again."
            ),
        },
    )
    target = PluralField(required=False)
    fuzzy = FuzzyField(required=False)
    review = forms.ChoiceField(
        label=gettext_lazy("Review state"),
        choices=[
            (state, get_state_label(state, label, True))
            for state, label in StringState.choices
            if state not in {STATE_READONLY, STATE_EMPTY}
        ],
        required=False,
        widget=forms.RadioSelect,
        error_messages={
            "invalid_choice": gettext_lazy(
                "This review state is not available for this string. "
                "Reload the editor and select an available state."
            ),
        },
    )
    explanation = forms.CharField(
        widget=MarkdownTextarea,
        label=gettext_lazy("Explanation"),
        help_text=gettext_lazy(
            "Additional explanation to clarify meaning or usage of the string."
        ),
        max_length=1000,
        required=False,
    )

    def __init__(self, user: User, unit: Unit, *args, **kwargs) -> None:
        translation = unit.translation
        component = translation.component
        kwargs["initial"] = {
            "unit_id": unit.pk,
            "checksum": unit.checksum,
            "contentsum": hash_to_checksum(unit.edit_content_hash),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "initial_state": unit.state,
            "target": unit,
            "fuzzy": unit.fuzzy,
            "review": unit.state,
            "explanation": unit.explanation,
        }
        kwargs["auto_id"] = f"id_{unit.checksum}_%s"
        super().__init__(unit, *args, **kwargs)
        user_can_edit = user.has_perm("unit.edit", unit)
        user_can_review = user.has_perm("unit.review", translation)
        if unit.readonly:
            self.fields["target"].widget.attrs["readonly"] = 1
            # checkbox cannot be read-only, so hide it instead
            self.fields["fuzzy"].widget = forms.HiddenInput()
            self.fields["review"].choices = [
                (state, label)
                for state, label in StringState.choices
                if state == STATE_READONLY
            ]
        else:
            # Filter fuzzy state choices based on current unit state
            # STATE_NEEDS_CHECKING and STATE_NEEDS_REWRITING are only shown
            # if the unit is currently in that state
            if unit.state == STATE_NEEDS_CHECKING:
                states_to_hide = {STATE_FUZZY, STATE_NEEDS_REWRITING}
                self.fields["fuzzy"].label = StringState(STATE_NEEDS_CHECKING).label
            elif unit.state == STATE_NEEDS_REWRITING:
                states_to_hide = {STATE_FUZZY, STATE_NEEDS_CHECKING}
                self.fields["fuzzy"].label = StringState(STATE_NEEDS_REWRITING).label
            else:
                states_to_hide = {STATE_NEEDS_CHECKING, STATE_NEEDS_REWRITING}
            self.fields["review"].choices = [
                (state, get_state_label(state, label, True))
                for state, label in StringState.choices
                if state not in {STATE_READONLY, STATE_EMPTY} | states_to_hide
            ]
        if not user_can_edit:
            state = StringState(unit.state)
            self.fields["review"].choices = [
                (
                    state,
                    get_state_label(state, state.label, translation.enable_review),
                )
            ]
            self.fields["review"].disabled = True
        self.user_can_edit = user_can_edit
        self.user = user
        self.fields["target"].widget.profile = user.profile
        self.fields["target"].widget.unit = unit
        # Avoid failing validation on untranslated string
        if args:
            self.fields["review"].choices.append((STATE_EMPTY, ""))
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.helper.layout = Layout(
            Field("target"),
            Field("fuzzy"),
            Field("unit_id"),
            Field("checksum"),
            Field("contentsum"),
            Field("translationsum"),
            Field("initial_state"),
            InlineRadios("review", css_class="review_radio"),
            Field("explanation"),
        )
        if user_can_review or not user_can_edit:
            self.fields["fuzzy"].widget = forms.HiddenInput()
        else:
            self.fields["review"].widget = forms.HiddenInput()
        if component.is_glossary:
            self.can_save_explanation = not component.locked and (
                user_can_edit or user.has_perm("meta:unit.flag", translation)
            )
            if not self.can_save_explanation:
                self.fields["explanation"].widget = forms.Textarea(
                    attrs={"readonly": True, "dir": "auto"}
                )
                if user.has_perm("comment.add", translation):
                    self.fields["explanation"].help_text = gettext(
                        "To propose an explanation change, leave a comment."
                    )
            if unit.is_source:
                self.fields["explanation"].label = gettext("Source string explanation")
            else:
                self.fields["explanation"].label = gettext("Translation explanation")
        else:
            self.fields["explanation"].widget = forms.HiddenInput()

    def clean_explanation(self) -> str:
        explanation = self.cleaned_data["explanation"]
        if (
            self.unit.translation.component.is_glossary
            and "suggest" in self.data
            and "explanation" in self.data
            and normalize_newlines(explanation)
            != normalize_newlines(self.unit.explanation.strip())
        ):
            message = gettext(
                "Suggestions can only change the translation. "
                "To suggest a translation, restore the original explanation."
            )
            if self.can_save_explanation:
                message += " " + gettext(
                    "To save the explanation directly, use Save and stay."
                )
            raise ValidationError(message)
        return explanation

    def clean(self) -> None:
        super().clean()

        # Check required fields
        required = {"target", "contentsum", "translationsum"}
        if not required.issubset(self.cleaned_data):
            return

        unit = self.unit
        initial_state = self.cleaned_data.get("initial_state")
        state_changed = initial_state is not None and initial_state != unit.state
        if state_changed:
            # A formerly available choice can become invalid after a state change.
            # Report the conflict instead of also reporting an invalid choice.
            self.errors.pop("review", None)

        if self.cleaned_data["contentsum"] != unit.edit_content_hash:
            raise ValidationError(
                gettext(
                    "The source string has changed meanwhile. "
                    "Please check your changes."
                )
            )

        if self.cleaned_data["translationsum"] != unit.get_target_hash():
            # Allow repeated edits by the same author
            last_author = unit.get_last_content_change()[0]
            if last_author != self.user:
                raise ValidationError(
                    gettext(
                        "The translation of the string has changed meanwhile. "
                        "Please check your changes."
                    )
                )

        if (
            initial_state is not None
            and self.user_can_edit
            and "suggest" not in self.data
            and state_changed
        ):
            # Allow repeated edits by the same author, matching the
            # translationsum exemption above: when the user's own save
            # changed the review state, tolerate the stale initial_state
            # from a browser-cached form.
            last_author = unit.get_last_content_change()[0]
            if last_author == self.user:
                self.cleaned_data["initial_state"] = unit.state
            else:
                unit.validate_review_state(initial_state)

        fuzzy_state = unit.state if unit.state in FUZZY_STATES else STATE_FUZZY

        validate_translation_text_length(
            unit,
            self.cleaned_data["target"],
            add_alternative="add_alternative" in self.data,
            allow_stored=True,
        )
        if self.user.has_perm(
            "unit.review", unit.translation
        ) and self.cleaned_data.get("review"):
            cleaned_state = int(self.cleaned_data["review"])
            # if the unit is already in a fuzzy state and the new state is also
            # a fuzzy state, retain the unit's original fuzzy state.
            if cleaned_state in FUZZY_STATES:
                self.cleaned_data["state"] = fuzzy_state
            else:
                self.cleaned_data["state"] = cleaned_state
        elif self.cleaned_data["fuzzy"]:
            self.cleaned_data["state"] = fuzzy_state
        else:
            self.cleaned_data["state"] = STATE_TRANSLATED


class ZenTranslationForm(TranslationForm):
    def __init__(
        self, user: User, unit, *args, form_action: str | None = None, **kwargs
    ) -> None:
        super().__init__(user, unit, *args, **kwargs)
        self.helper.form_action = form_action or reverse(
            "save_zen", kwargs={"path": unit.translation.get_url_path()}
        )
        self.helper.form_tag = True
        self.helper.disable_csrf = False
        self.fields["target"].widget.attrs["zen-mode"] = True
        if not self.user_can_edit:
            for field in ["target", "fuzzy", "review"]:
                self.fields[field].widget.attrs["disabled"] = 1


class DownloadForm(forms.Form):
    q = QueryField()
    format = forms.ChoiceField(
        label=gettext_lazy("File format"),
        choices=[],
        initial="po",
        required=True,
        widget=forms.RadioSelect,
    )

    def __init__(
        self, translation: Translation, *args, user: User | None = None, **kwargs
    ) -> None:
        super().__init__(*args, **kwargs)
        self.fields["format"].choices = [
            (x.name, x.verbose) for x in EXPORTERS.values() if x.supports(translation)
        ]
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(
            SearchField("q", user=user, project=get_saved_search_project(translation)),
            InlineRadios("format"),
        )


class SimpleUploadForm(FieldDocsMixin, forms.Form):
    """Base form for uploading a file."""

    file = forms.FileField(
        label=gettext_lazy("File"),
        validators=[validate_translation_upload_size, validate_file_extension],
    )
    ignore_language = forms.BooleanField(
        label=gettext_lazy("Ignore language mismatch"),
        help_text=gettext_lazy(
            "Allow uploading a file that declares a different translation language."
        ),
        required=False,
    )
    method = forms.ChoiceField(
        label=gettext_lazy("File upload mode"),
        choices=FileUploadMethod.choices,
        widget=forms.RadioSelect,
        required=True,
    )
    fuzzy = forms.ChoiceField(
        label=gettext_lazy('Processing of "Needs editing" strings'),
        choices=(
            ("", gettext_lazy("Do not import")),
            ("process", gettext_lazy('Import as "Needs editing"')),
            ("approve", gettext_lazy("Import as translated")),
        ),
        required=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Field("file"),
            Field("ignore_language"),
            Field("method", template="%s/layout/radioselect_upload_method.html"),
            Field("fuzzy"),
        )

    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        return ("user/files", f"upload-{field.name}")

    def remove_translation_choice(self, value) -> None:
        """Remove given file upload method from choices."""
        choices = self.fields["method"].choices
        self.fields["method"].choices = [
            choice for choice in choices if choice[0] != value
        ]


class UploadForm(SimpleUploadForm):
    """Uploading form with the option to overwrite current messages."""

    conflicts = forms.ChoiceField(
        label=gettext_lazy("Conflict handling"),
        help_text=gettext_lazy(
            "Whether to overwrite existing translations if the string is "
            "already translated."
        ),
        choices=(
            ("", gettext_lazy("Change only untranslated strings")),
            ("replace-translated", gettext_lazy("Change translated strings")),
            (
                "replace-approved",
                gettext_lazy("Change translated and approved strings"),
            ),
        ),
        required=False,
        initial="replace-translated",
    )

    def __init__(self, *args, **kwargs) -> None:
        self.review_permission: bool | PermissionResult = kwargs.pop(
            "review_permission", False
        )
        super().__init__(*args, **kwargs)
        self.helper.layout.fields.append(Field("conflicts"))

    def clean_conflicts(self) -> str:
        conflicts = cast("str", self.cleaned_data["conflicts"])
        if conflicts == "replace-approved" and not self.review_permission:
            reason = getattr(self.review_permission, "reason", None)
            raise ValidationError(
                reason or gettext("Insufficient privileges for reviewing strings.")
            )
        return conflicts


class ExtraUploadForm(UploadForm):
    """Advanced upload form for users who can override authorship."""

    author_name = forms.CharField(label=gettext_lazy("Author name"))
    author_email = EmailField(label=gettext_lazy("Author e-mail"))

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper.layout.fields.append(Field("author_name"))
        self.helper.layout.fields.append(Field("author_email"))


def get_upload_form(user: User, translation: Translation, *args, **kwargs):
    """Return correct upload form based on user permissions."""
    form: type[SimpleUploadForm]
    if user.has_perm("upload.authorship", translation):
        form = ExtraUploadForm
        kwargs["initial"] = {"author_name": user.full_name, "author_email": user.email}
    elif user.has_perm("upload.overwrite", translation):
        form = UploadForm
    else:
        form = SimpleUploadForm
    review_permission: bool | PermissionResult = True
    if form != SimpleUploadForm:
        review_permission = user.has_perm("unit.review", translation)
        kwargs["review_permission"] = review_permission
    result = form(*args, **kwargs)
    for method in [x[0] for x in result.fields["method"].choices]:
        if not check_upload_method_permissions(user, translation, method):
            result.remove_translation_choice(method)
    # Remove approved choice for non review projects
    if not review_permission and form != SimpleUploadForm:
        result.fields["conflicts"].choices = [
            choice
            for choice in result.fields["conflicts"].choices
            if choice[0] != "replace-approved"
        ]
    return result


def get_saved_search_project(obj) -> Project | None:
    """Return the project whose saved searches apply to a search scope."""
    if isinstance(obj, Project):
        return obj
    if isinstance(obj, (Component, ProjectLanguage, Category)):
        return obj.project
    if isinstance(obj, Translation):
        return obj.component.project
    if isinstance(obj, CategoryLanguage):
        return obj.category.project
    return None


class SearchForm(forms.Form):
    """Text-searching form."""

    q = QueryField()
    sort_by = forms.CharField(required=False, widget=forms.HiddenInput)
    checksum = ChecksumField(required=False)
    offset = forms.IntegerField(min_value=-1, required=False, widget=forms.HiddenInput)
    offset_kwargs: ClassVar[dict[str, str]] = {}

    @staticmethod
    def get_initial(request: AuthenticatedHttpRequest):
        if "q" in request.GET:
            return {"q": request.GET["q"]}
        return None

    def __init__(
        self,
        *,
        request: AuthenticatedHttpRequest,
        language: Language | None = None,
        show_builder=True,
        obj: Project
        | Translation
        | Component
        | ProjectLanguage
        | Category
        | CategoryLanguage
        | Workspace
        | WorkspaceLanguage
        | Language
        | None = None,
        query_data: QueryDict | None = None,
        **kwargs,
    ) -> None:
        """Generate choices for other components in the same project."""
        self.user = request.user
        self.language = language
        sort_by = get_sort_name(request, obj, query_data=query_data)
        self.sort_name = sort_by["name"]
        self.sort_query = sort_by["query"]
        super().__init__(**kwargs)

        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Div(
                Field("offset", **self.offset_kwargs),
                SearchField(
                    "q",
                    user=self.user,
                    project=get_saved_search_project(obj),
                    allow_save=True,
                ),
                Field("sort_by", template="snippets/sort-field.html"),
                css_class="btn-toolbar column-gap-3",
                role="toolbar",
            ),
            ContextDiv(
                template="snippets/query-builder.html",
                context={
                    "user": self.user,
                    "show_builder": show_builder,
                    "language": self.language,
                },
            ),
            Field("checksum"),
            # Add hidden submit button so that submission via enter works
            # See https://stackoverflow.com/a/477699/225718
            ContextDiv(template="snippets/hidden-submit.html"),
        )

    def get_name(self):
        """Return verbose name for a search."""
        return FILTERS.get_search_name(self.cleaned_data.get("q", ""))

    def clean_offset(self):
        if self.cleaned_data.get("offset") is None:
            self.cleaned_data["offset"] = 1
        return self.cleaned_data["offset"]

    def items(self):
        items = []
        # Skip checksum and offset as these change
        ignored = {"offset", "checksum"}
        for param in sorted(self.cleaned_data):
            value = self.cleaned_data[param]
            # We don't care about empty values or ignored ones
            if value is None or param in ignored:
                continue
            if isinstance(value, bool):
                # Only store true values
                if value:
                    items.append((param, "1"))
            elif isinstance(value, int):
                # Avoid storing 0 values
                if value > 0:
                    items.append((param, str(value)))
            elif isinstance(value, datetime):
                # Convert date to string
                items.append((param, value.date().isoformat()))
            elif isinstance(value, list):
                items.extend((param, val) for val in value)
            elif isinstance(value, User):
                items.append((param, value.username))
            elif value:
                # It should be a string here
                items.append((param, value))
        return items

    def urlencode(self):
        return urlencode(self.items())

    def reset_offset(self):
        """
        Reset form offset.

        This is needed to avoid issues when using the form as the default for
        any new search.
        """
        data = copy_form_data(self.data)  # pylint: disable=access-member-before-definition
        data["offset"] = "1"
        data["checksum"] = ""
        self.data = data
        return self


class PositionSearchForm(SearchForm):
    offset = forms.IntegerField(min_value=-1, required=False)
    offset_kwargs: ClassVar[dict[str, str]] = {
        "template": "snippets/position-field.html"
    }


class MergeForm(UnitForm):
    """Simple form for merging the translation of two units."""

    merge = forms.IntegerField()

    def __init__(self, user: User, unit: Unit, *args, **kwargs) -> None:
        self.user = user
        super().__init__(unit, *args, **kwargs)

    def clean(self):
        super().clean()
        if "merge" not in self.cleaned_data:
            return None
        unit = self.unit
        translation = unit.translation
        project = translation.component.project
        custom_sources = bool(project.translation_parent_language_ids)
        filter_kwargs: dict[str, Any] = {
            "pk": self.cleaned_data["merge"],
            "translation__component__project": project,
            "translation__language": translation.language,
        }
        if not translation.is_source:
            filter_kwargs["check_source"] = unit.effective_source
            filter_kwargs["check_source_language"] = unit.effective_source_language.pk
            if custom_sources:
                plural = unit.effective_source_plural
                filter_kwargs.update(
                    check_source_number=plural.number,
                    check_source_formula=plural.formula,
                    check_source_type=plural.type,
                )
        try:
            self.cleaned_data["merge_unit"] = (
                Unit.objects.filter_access(self.user)
                .exclude_blocked(custom_sources=custom_sources)
                .with_effective_source(custom_sources=custom_sources, select=False)
                .get(**filter_kwargs)
            )
        except Unit.DoesNotExist as error:
            raise ValidationError(
                gettext("Could not find the merged string.")
            ) from error
        return self.cleaned_data


class RevertForm(UnitForm):
    """Form for reverting edits."""

    revert = forms.IntegerField()

    def clean(self):
        super().clean()
        if "revert" not in self.cleaned_data:
            return None
        try:
            change = Change.objects.get(pk=self.cleaned_data["revert"], unit=self.unit)
        except Change.DoesNotExist as error:
            raise ValidationError(
                gettext("Could not find the reverted change.")
            ) from error
        if not change.can_revert():
            raise ValidationError(gettext("Could not find the reverted change."))
        self.cleaned_data["revert_change"] = change
        return self.cleaned_data


class AutoForm(forms.Form):
    """Automatic translation form."""

    COMPONENT_CHOICE_LIMIT = 30
    COMPONENT_ID_HELP_TEXT = gettext_lazy("Enter a source component ID.")
    COMPONENT_ALTERNATIVES_HELP_TEXT = format_lazy(
        gettext_lazy(
            "With {count} or more eligible source components, a project/component path "
            "is also accepted. In that case, component and project operations also "
            "accept a component slug from the target project."
        ),
        count=COMPONENT_CHOICE_LIMIT,
    )
    COMPONENT_PROJECT_HELP_TEXT = gettext_lazy(
        "Leave blank to use eligible components from each target component's project."
    )
    COMPONENT_WORKSPACE_HELP_TEXT = gettext_lazy(
        "Leave blank to use eligible components in the current workspace."
    )

    mode = forms.ChoiceField(
        label=gettext_lazy("Automatic translation mode"),
        choices=[
            ("suggest", gettext_lazy("Add as suggestion")),
            ("translate", gettext_lazy("Add as translation")),
            ("fuzzy", gettext_lazy('Add as "Needing edit"')),
            ("approved", gettext_lazy("Add as approved translation")),
        ],
        initial="suggest",
    )
    q = QueryField(
        required=True,
        initial="state:<translated",
        help_text=gettext_lazy(
            "Please note that translating all strings will "
            "discard all existing translations."
        ),
    )
    auto_source = forms.ChoiceField(
        label=gettext_lazy("Source of automated translations"),
        choices=[
            ("others", gettext_lazy("Other translation components")),
            ("mt", gettext_lazy("Machine translation")),
        ],
        initial="others",
        widget=forms.RadioSelect,
    )
    component = forms.ChoiceField(
        label=gettext_lazy("Component"),
        required=False,
        help_text=format_lazy(
            "{} {} {}",
            COMPONENT_ID_HELP_TEXT,
            COMPONENT_ALTERNATIVES_HELP_TEXT,
            COMPONENT_PROJECT_HELP_TEXT,
        ),
        initial="",
    )
    engines = forms.MultipleChoiceField(
        label=gettext_lazy("Translation services"), choices=[], required=False
    )
    threshold = forms.IntegerField(
        label=gettext_lazy("Score threshold"),
        initial=MACHINERY_DEFAULT_THRESHOLD,
        min_value=1,
        max_value=100,
    )

    def set_machinery_choices(
        self, machinery_settings: dict[str, SettingsDict]
    ) -> None:
        engines = sorted(
            (
                (selector, MACHINERY[selector.partition(":")[0]])
                for selector in machinery_settings
                if selector.partition(":")[0] in MACHINERY
            ),
            key=lambda item: (item[1].name.casefold(), item[0]),
        )
        choices = [
            (selector, f"{engine.name} ({selector})") for selector, engine in engines
        ]
        seen = {selector for selector, _ in choices}
        for selector, engine in engines:
            if slug := machinery_settings[selector].get("_installation_slug"):
                slug_selector = f"{engine.get_identifier()}:{slug}"
                if slug_selector not in seen:
                    choices.append((slug_selector, f"{engine.name} ({slug_selector})"))
                    seen.add(slug_selector)
        for _, engine in engines:
            if sum(other is engine for _, other in engines) == 1:
                choices.append((engine.get_identifier(), engine.name))
        self.fields["engines"].choices = choices
        memory = [choice for choice, _ in choices if choice == "weblate"]
        if memory:
            self.fields["engines"].initial = memory[:1]

    def __init__(
        self, obj: Component | Project | Workspace | None, user=None, *args, **kwargs
    ) -> None:
        """Generate choices for other components in the same project."""
        kwargs.setdefault("auto_id", "id_auto_%s")
        super().__init__(*args, **kwargs)
        if (
            self.is_bound
            and self.data.get("auto_source") == "mt"
            and self.data.get("component")
        ):
            self.data = copy_form_data(self.data)
            self.data["component"] = ""
        self.obj = obj
        self.project: Project | None = None
        machinery_settings = {}

        if isinstance(obj, Component):
            self.components = obj.project.component_set.filter(
                source_language=obj.source_language
            ) | Component.objects.filter(
                source_language_id=obj.source_language_id,
                project__contribute_shared_tm=True,
            ).exclude(project=obj.project)
            machinery_settings = obj.project.get_machinery_settings()
            self.project = obj.project
        elif isinstance(obj, Project):
            self.components = obj.component_set.filter(
                source_language_id__in=obj.source_language_ids
            ) | Component.objects.filter(
                source_language_id__in=obj.source_language_ids,
                project__contribute_shared_tm=True,
            ).exclude(project=obj)
            machinery_settings = obj.get_machinery_settings()
            self.project = obj
        elif isinstance(obj, Workspace):
            self.components = Component.objects.filter(project__workspace=obj)
            projects = Project.objects.filter(workspace=obj).order()
            if user is not None:
                projects = user.allowed_projects.filter(workspace=obj).order()
            for project in projects:
                machinery_settings.update(project.get_machinery_settings())
        else:
            # Site-wide add-ons
            self.components = Component.objects.all()
            from weblate.machinery.models import machinery_settings_for_project  # ruff: ignore[import-outside-top-level]

            machinery_settings = machinery_settings_for_project()

        if user is not None:
            self.components = self.components.filter_access(user)

        if isinstance(obj, Workspace):
            scope_help = self.COMPONENT_WORKSPACE_HELP_TEXT
            all_components_label = gettext(
                "All eligible components in current workspace"
            )
        else:
            scope_help = self.COMPONENT_PROJECT_HELP_TEXT
            all_components_label = (
                gettext("All eligible components in current project")
                if self.project is not None
                else gettext("Eligible components from each target component's project")
            )

        # Fetching first few entries is faster than doing a count query on possibly
        # thousands of components
        if (
            len(self.components.values_list("id")[: self.COMPONENT_CHOICE_LIMIT])
            == self.COMPONENT_CHOICE_LIMIT
        ):
            # Bare slugs require a project; IDs and paths work in every scope.
            input_help = (
                gettext(
                    "You can also enter a component slug from the current project "
                    "or a project/component path."
                )
                if self.project is not None
                else gettext("You can also enter a project/component path.")
            )
            self.fields["component"] = forms.CharField(
                required=False,
                label=gettext("Component"),
                help_text=format_lazy(
                    "{} {} {}", self.COMPONENT_ID_HELP_TEXT, input_help, scope_help
                ),
            )
        else:
            choices = [
                (s.id, str(s))
                for s in self.components.order_project().prefetch_related("project")
            ]
            self.fields["component"].choices = [("", all_components_label), *choices]
            self.fields["component"].help_text = scope_help

        self.set_machinery_choices(machinery_settings)

        if "q" not in self.initial:
            self.initial["q"] = "state:<translated"

        if user is None or not (obj is None or user.has_perm("unit.review", obj)):
            self.fields["mode"].choices = [
                choice
                for choice in self.fields["mode"].choices
                if choice[0] != "approved"
            ]

        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            Field("mode"),
            SearchField("q", user=user, project=self.project),
            InlineRadios("auto_source"),
            Div("component", css_id="auto_source_others"),
            Div("engines", "threshold", css_id="auto_source_mt"),
        )

    def clean_component(self):
        if self.cleaned_data.get("auto_source") == "mt":
            return None
        component = self.cleaned_data["component"]
        if not component:
            return None
        if component.isdigit():
            try:
                result = self.components.get(pk=component)
            except Component.DoesNotExist as error:
                raise ValidationError(gettext("Component not found!")) from error
        elif "/" not in component:
            if self.project is None:
                raise ValidationError(
                    gettext("Enter component ID or project/component slug.")
                )
            try:
                result = self.components.get(slug=component, project=self.project)
            except (Component.DoesNotExist, Component.MultipleObjectsReturned) as error:
                raise ValidationError(gettext("Component not found!")) from error
        else:
            try:
                result = self.components.get_by_path(component)
            except (Component.DoesNotExist, Component.MultipleObjectsReturned) as error:
                raise ValidationError(gettext("Component not found!")) from error
        if (
            isinstance(self.obj, Component)
            and result.source_language != self.obj.source_language
        ):
            raise ValidationError(
                gettext(
                    "Source component needs to have same source language as target one."
                )
            )
        return result.pk


class CommentForm(forms.Form):
    """Simple commenting form."""

    scope = forms.ChoiceField(
        label=gettext_lazy("Scope"),
        help_text=gettext_lazy(
            "Is your comment specific to this translation, or generic for all of them?"
        ),
        choices=(
            (
                "report",
                gettext_lazy("Report issue with the source string"),
            ),
            (
                "global",
                gettext_lazy(
                    "Source string comment, suggestions for changes to this string"
                ),
            ),
            (
                "translation",
                gettext_lazy("Translation comment, discussions with other translators"),
            ),
        ),
    )
    comment = NormalizedNewlineCharField(
        widget=MarkdownTextarea,
        label=gettext_lazy("New comment"),
        help_text=gettext_lazy("You can use Markdown and mention users by @username."),
        max_length=1000,
    )

    def __init__(self, translation: Translation, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        remove: set[str] = set()
        # Remove bug-report in case source review is not enabled
        if not translation.component.project.source_review:
            remove.add("report")
        # Remove translation comment when commenting on source
        if translation.is_source:
            remove.add("translation")
        self.fields["scope"].choices = [
            choice for choice in self.fields["scope"].choices if choice[0] not in remove
        ]


class EngageForm(forms.Form):
    """Form to choose language for engagement widgets."""

    lang = LanguageCodeChoiceField(
        Language.objects.none(),
        empty_label=gettext_lazy("All languages"),
        required=False,
        to_field_name="code",
    )
    component = forms.ModelChoiceField(
        Component.objects.none(),
        required=False,
        empty_label=gettext_lazy("All components"),
    )

    def __init__(self, user: User, project, *args, **kwargs) -> None:
        """Dynamically generate choices for used languages in the project."""
        super().__init__(*args, **kwargs)

        language_field = cast("LanguageCodeChoiceField", self.fields["lang"])
        language_field.queryset = project.languages
        language_field.choices = [
            ("", language_field.empty_label),
            *sort_choices(
                [(language.code, str(language)) for language in language_field.queryset]
            ),
        ]
        self.fields["component"].queryset = (
            project.component_set.filter_access(user).prefetch().order()
        )


class FullLanguageForm(forms.Form):
    """Form for requesting a new language."""

    lang: forms.Field = forms.MultipleChoiceField(
        label=gettext_lazy("Languages"), choices=[], widget=forms.SelectMultiple
    )
    obj: Category | Project

    def __init__(self, user: User, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.user = user
        languages = self.get_lang_objects()
        self.fields["lang"].choices = languages.as_choices(user=user)

    def get_lang_objects(self) -> LanguageQuerySet:
        raise NotImplementedError


class RestrictedLanguageForm(FullLanguageForm):
    lang: forms.Field = forms.ChoiceField(
        label=gettext_lazy("Language"), choices=[], widget=forms.Select
    )
    obj: Category | Project

    def __init__(self, user: User, *args, **kwargs) -> None:
        super().__init__(user, *args, **kwargs)
        self.fields["lang"].choices = [
            ("", gettext("Please choose")),
            *self.fields["lang"].choices,
        ]

    def get_lang_objects(self) -> LanguageQuerySet:
        project = self.obj.project if isinstance(self.obj, Category) else self.obj
        return super().get_lang_objects().filter_for_add(project)

    def clean_lang(self):
        # Compatibility with NewLanguageOwnerForm
        return [self.cleaned_data["lang"]]


class NewComponentLanguageOwnerForm(FullLanguageForm):
    def get_lang_objects(self) -> LanguageQuerySet:
        return self.component.get_all_available_languages()

    def __init__(self, user: User, component: Component, *args, **kwargs) -> None:
        self.component = component
        self.obj = component.project
        super().__init__(user, *args, **kwargs)


class NewComponentLanguageForm(RestrictedLanguageForm, NewComponentLanguageOwnerForm):
    """Form for requesting a new language."""


class NewProjectOrCategoryLanguageOwnerForm(FullLanguageForm):
    """Form for adding a new language to all components in a project or a category."""

    def get_lang_objects(self) -> LanguageQuerySet:
        # Get all child components
        components = self.obj.components_user_can_add_new_language(self.user)
        components_count = components.count()

        # Count source and target languages
        source_languages = components.annotate(count=Count("id")).values_list(
            "source_language", "count"
        )
        target_languages = components.annotate(
            count=Count("translation__id")
        ).values_list("translation__language", "count")

        # Summarize language count
        language_counter: dict[int, int] = defaultdict(int)
        for language_id, count in chain(source_languages, target_languages):
            language_counter[language_id] += count

        languages_in_all_components = [
            language_id
            for language_id, count in language_counter.items()
            if count >= components_count
        ]

        # Exclude already existing languages from the list
        return Language.objects.exclude(id__in=languages_in_all_components)

    def __init__(self, user: User, obj: Category | Project, *args, **kwargs) -> None:
        self.obj = obj
        super().__init__(user, *args, **kwargs)


class NewProjectOrCategoryLanguageForm(
    RestrictedLanguageForm, NewProjectOrCategoryLanguageOwnerForm
):
    pass


def get_new_project_or_category_language_form(
    request: AuthenticatedHttpRequest, obj: Category | Project
) -> type[NewProjectOrCategoryLanguageForm | NewProjectOrCategoryLanguageOwnerForm]:
    if not request.user.has_perm("translation.add", obj):
        raise PermissionDenied
    if request.user.has_perm("translation.add_more", obj):
        return NewProjectOrCategoryLanguageOwnerForm
    return NewProjectOrCategoryLanguageForm


def get_new_component_language_form(
    request: AuthenticatedHttpRequest, component: Component
) -> type[NewComponentLanguageOwnerForm | NewComponentLanguageForm]:
    """Return new language form for user."""
    if not request.user.has_perm("translation.add", component):
        raise PermissionDenied
    if request.user.has_perm("translation.add_more", component):
        return NewComponentLanguageOwnerForm
    return NewComponentLanguageForm


class UnitFlagsForm(FieldDocsMixin, forms.Form):
    source_flags = FlagField(
        label=gettext_lazy("Source flags — all languages"),
        required=False,
        help_text=gettext_lazy(
            "These flags are inherited by every translation of this string."
        ),
    )
    translation_flags = FlagField(
        label=gettext_lazy("Translation flags — this language"),
        required=False,
        help_text=gettext_lazy(
            "These flags apply only to this translation. Source read-only cannot be overridden."
        ),
    )

    def __init__(self, *args, unit: Unit, user: User, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.unit = unit
        self.user = user
        self.targets = {"source_flags": unit.source_unit}
        if unit.is_source:
            del self.fields["translation_flags"]
        else:
            self.targets["translation_flags"] = unit
            self.fields["translation_flags"].label = gettext(
                "Translation flags — %(language)s"
            ) % {
                "language": unit.translation.language,
            }
        for name, target in self.targets.items():
            self.fields[name].initial = target.extra_flags
            self.fields[name].disabled = not user.has_perm(
                "meta:unit.flag", target.translation
            )
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.disable_csrf = True

    def get_field_doc(self, field: forms.Field) -> tuple[str, str]:
        return ("admin/translating", "additional-flags")

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        for name, target in self.targets.items():
            if (
                self.fields[name].disabled
                and name in self.data
                and self.data[name] != target.extra_flags
            ):
                raise ValidationError(
                    gettext("You do not have permission to edit these flags.")
                )
            if name in cleaned and not target.can_set_extra_flags(
                self.user, cleaned[name]
            ):
                self.add_error(
                    name, gettext("You do not have permission to create terminology.")
                )
        return cleaned

    def save(self) -> None:
        for name, target in self.targets.items():
            if not self.fields[name].disabled:
                target.update_extra_flags(self.cleaned_data[name], self.user)
                if target.is_source and not self.unit.is_source:
                    self.unit.refresh_from_db()
                    self.unit.source_unit = target
                    self.unit.__dict__.pop("all_flags", None)
                    self.unit.__dict__.pop("untranslatable", None)
                    self.unit.store_old_unit(self.unit)


class ContextForm(FieldDocsMixin, forms.ModelForm):
    class Meta:
        model = Unit
        fields = ("explanation", "labels", "extra_flags")
        # ruff: ignore[mutable-class-default]
        widgets = {
            "labels": forms.CheckboxSelectMultiple(),
            "explanation": MarkdownTextarea,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "extra_flags": FlagField,
        }

    doc_links: ClassVar[dict[str, tuple[str, str]]] = {
        "explanation": ("admin/translating", "additional-explanation"),
        "labels": ("devel/translations", "labels"),
        "extra_flags": ("admin/translating", "additional-flags"),
    }

    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        return self.doc_links[field.name]

    def clean_extra_flags(self) -> str:
        flags = self.cleaned_data["extra_flags"]
        if not self.instance.can_set_extra_flags(self.user, flags):
            raise ValidationError(
                gettext("You do not have permission to create terminology.")
            )
        return flags

    def __init__(
        self, data=None, instance=None, user=None, *, include_flags=True, **kwargs
    ) -> None:
        kwargs["initial"] = {"labels": list(instance.all_labels)}
        super().__init__(data=data, instance=instance, **kwargs)
        project = instance.translation.component.project
        self.fields["labels"].queryset = project.label_set.order()
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Field("explanation"),
            Field("labels"),
            ContextDiv(
                template="snippets/labels_description.html",
                context={"project": project, "user": user},
            ),
        )
        if include_flags:
            self.helper.layout.append(Field("extra_flags"))
        else:
            del self.fields["extra_flags"]
        self.user = user

    def clean_explanation(self) -> str:
        explanation = self.cleaned_data["explanation"]
        validate_changed_text_length([explanation], [self.instance.explanation])
        return explanation

    def save(self, commit=True):
        self.instance.update_explanation(
            self.cleaned_data["explanation"], self.user, save=False
        )
        if "extra_flags" in self.cleaned_data:
            self.instance.update_extra_flags(
                self.cleaned_data["extra_flags"], self.user, save=False
            )
        if commit:
            self.instance.save(same_content=True)
            self.instance.save_labels(self.cleaned_data["labels"], self.user)
            return self.instance
        return super().save(commit)


class ProjectMemberManageForm(UserManageForm):
    def __init__(self, project: Project, *args, **kwargs) -> None:
        self.project = project
        super().__init__(*args, **kwargs)

    def clean_user(self) -> User:
        user = self.cleaned_data["user"]
        if (
            user.is_internal
            or not user.groups.filter(defining_project=self.project).exists()
        ):
            raise ValidationError(gettext("Could not find any such user."))
        return user


class TeamAssignableUserMixin:
    allow_bot_user = False
    cleaned_data: dict[str, Any]

    def clean_user(self) -> User | None:
        user = self.cleaned_data["user"]
        if user is not None:
            validate_team_assignable_user(user, allow_bot=self.allow_bot_user)
        return user


def get_limit_languages_queryset(
    project: Project, group_id: int | None = None, user_id: int | None = None
) -> LanguageQuerySet:
    """Keep only this membership's removed language limits selectable."""
    if group_id is None or user_id is None:
        return Language.objects.filter(pk__in=project.languages).order()
    return Language.objects.filter(
        Q(pk__in=project.languages)
        | Q(
            pk__in=TeamMembership.limit_languages.through.objects.filter(
                teammembership__group_id=group_id,
                teammembership__user_id=user_id,
            ).values("language_id")
        )
    ).order()


class UserContributionCleanupForm(UserManageForm):
    revert_edits = forms.BooleanField(
        required=False,
        label=gettext_lazy("Revert user edits"),
        help_text=gettext_lazy(
            "Revert the latest translation edits from this user in the current project."
        ),
    )
    reject_suggestions = forms.BooleanField(
        required=False,
        label=gettext_lazy("Reject user suggestions"),
        help_text=gettext_lazy(
            "Reject all pending suggestions from this user in the current project."
        ),
    )
    delete_comments = forms.BooleanField(
        required=False,
        label=gettext_lazy("Delete user comments"),
        help_text=gettext_lazy(
            "Delete all comments from this user in the current project."
        ),
    )


class UserAddTeamForm(TeamAssignableUserMixin, UserManageForm):
    user_selected = forms.CharField(required=False, widget=forms.HiddenInput)
    make_admin = forms.BooleanField(
        required=False,
        initial=False,
        label=gettext_lazy("Team administrator"),
        help_text=gettext_lazy("Allow user to add or remove users from a team."),
    )
    limit_languages = LimitLanguagesField(Language.objects.none())

    def __init__(self, *args, team: Group | None = None, **kwargs) -> None:
        self.team = team
        super().__init__(*args, **kwargs)
        # The typed add form accepts a verified e-mail. Inline administration
        # controls post an existing member's user name, including names with @.
        user_field = cast("UserField", self.fields["user"])
        user_field.allow_email = (
            self.data.get("add_user") != "1" and self.data.get("user_selected") != "1"
        )
        if user_field.allow_email:
            user_field.help_text = gettext_lazy(
                "Please type in an existing Weblate account name or e-mail address."
            )
        limit_field = self.fields["limit_languages"]
        if team and team.defining_project_id:
            project = team.defining_project
            if project is None:
                msg = "Defining project ID exists without a project"
                raise RuntimeError(msg)
            user_value = (
                self.data.get(self.add_prefix("user")) if self.is_bound else None
            )
            try:
                selected_user = cast("UserField", self.fields["user"]).clean(user_value)
            except ValidationError:
                selected_user = None
            languages = get_limit_languages_queryset(
                project, team.pk, selected_user.pk if selected_user else None
            )
        else:
            languages = Language.objects.order()
        limit_field.queryset = languages
        limit_field.choices = get_language_code_choices(languages)

    def clean(self):
        cleaned_data = super().clean() or {}
        if self.team and (user := cleaned_data.get("user")):
            validate_admin_team_assignment(
                user,
                self.team,
                team_admin=bool(cleaned_data.get("make_admin")),
                limit_languages=(
                    None
                    if self.data.get("add_user") == "1"
                    and "limit_languages" not in self.data
                    else cleaned_data.get("limit_languages", [])
                ),
            )
        return cleaned_data


class UserBlockForm(UserContributionCleanupForm):
    user = UserField(
        label=gettext_lazy("User to block"),
        allow_email=False,
        help_text=gettext_lazy("Please type in an existing Weblate account name."),
    )
    expiry = forms.ChoiceField(
        label=gettext_lazy("Block duration"),
        choices=(
            ("", gettext_lazy("Block the user until I unblock")),
            ("1", gettext_lazy("Block the user for one day")),
            ("7", gettext_lazy("Block the user for one week")),
            ("30", gettext_lazy("Block the user for one month")),
        ),
        required=False,
    )
    note = forms.CharField(
        required=False,
        widget=forms.Textarea,
        label=gettext_lazy("Block note"),
        help_text=gettext_lazy(
            "Internal notes regarding blocking the user that are not visible to the user."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        if "auto_id" not in kwargs:
            kwargs["auto_id"] = "id_block_%s"
        super().__init__(*args, **kwargs)
        self.order_fields(
            [
                "user",
                "expiry",
                "note",
                "revert_edits",
                "reject_suggestions",
                "delete_comments",
            ]
        )


class ReportScope(TypedDict, total=False):
    workspace: Workspace
    project: Project
    category: Category
    component: Component


class ReportsForm(forms.Form):
    layout_fields: ClassVar[tuple[str, ...]] = (
        "period",
        "language",
        "sort_by",
        "sort_order",
    )

    period = DateRangeField(
        label=gettext_lazy("Report period"),
        required=True,
    )
    language = forms.ChoiceField(
        label=gettext_lazy("Language"),
        choices=[("", gettext_lazy("All languages"))],
        required=False,
    )
    sort_by = forms.ChoiceField(
        label=gettext_lazy("Sort by"),
        choices=[
            ("count", gettext_lazy("Strings translated")),
            ("date_joined", gettext_lazy("Date joined")),
        ],
        required=False,
    )
    sort_order = forms.ChoiceField(
        label=gettext_lazy("Sort order"),
        choices=[
            ("descending", gettext_lazy("Descending")),
            ("ascending", gettext_lazy("Ascending")),
        ],
    )

    def __init__(self, scope: ReportScope, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(*(Field(field) for field in self.layout_fields))
        self.fields["language"].choices = get_report_language_choices(scope)


def get_report_language_choices(scope: ReportScope):
    if not scope:
        languages = Language.objects.have_translation()
    elif "workspace" in scope:
        languages = Language.objects.filter(
            translation__component__project__workspace=scope["workspace"]
        ).distinct()
    elif "project" in scope:
        languages = Language.objects.filter(
            translation__component__project=scope["project"]
        ).distinct()
    elif "category" in scope:
        languages = Language.objects.filter(
            translation__component_id__in=scope["category"].all_component_ids
        ).distinct()
    elif "component" in scope:
        languages = Language.objects.filter(
            translation__component=scope["component"]
        ).exclude(pk=scope["component"].source_language_id)
    else:
        msg = f"Invalid scope: {scope}"
        raise ValueError(msg)
    return [("", gettext_lazy("All languages")), *languages.as_choices()]


class CountsReportsForm(ReportsForm):
    COUNTING_MODE_UNIQUE = "unique"
    COUNTING_MODE_ALL = "all"
    layout_fields = (*ReportsForm.layout_fields, "counting_mode")

    counting_mode = forms.ChoiceField(
        label=gettext_lazy("Counting mode"),
        help_text=gettext_lazy(
            "Choose whether repeated changes on the same string are counted once or "
            "as separate changes."
        ),
        choices=[
            (
                COUNTING_MODE_UNIQUE,
                gettext_lazy("Unique strings"),
            ),
            (
                COUNTING_MODE_ALL,
                gettext_lazy("All changes"),
            ),
        ],
        initial=COUNTING_MODE_UNIQUE,
        required=False,
    )


class CostEstimateReportsForm(forms.Form):
    layout_fields: ClassVar[tuple[str, ...]] = (
        "language",
        "q",
        "base_rate",
        "tm_threshold",
        "rate_new",
        "rate_needs_editing",
        "rate_tm_100",
        "rate_tm_fuzzy",
        "rate_repetition",
    )

    language = forms.ChoiceField(
        label=gettext_lazy("Language"),
        choices=[("", gettext_lazy("All languages"))],
        required=False,
    )
    q = QueryField(
        required=True,
        initial="state:<translated",
        label=gettext_lazy("Search filter"),
    )
    base_rate = forms.DecimalField(
        label=gettext_lazy("Base rate"),
        help_text=gettext_lazy("Price per source word."),
        initial=1,
        min_value=0,
        max_digits=12,
        decimal_places=4,
    )
    tm_threshold = forms.IntegerField(
        label=gettext_lazy("Translation memory threshold"),
        initial=MACHINERY_DEFAULT_THRESHOLD,
        min_value=MIN_COST_ESTIMATE_TM_THRESHOLD,
        max_value=100,
    )
    rate_new = forms.DecimalField(
        label=gettext_lazy("New strings rate"),
        initial=100,
        min_value=0,
        max_digits=6,
        decimal_places=2,
    )
    rate_needs_editing = forms.DecimalField(
        label=gettext_lazy("Needs editing rate"),
        initial=50,
        min_value=0,
        max_digits=6,
        decimal_places=2,
    )
    rate_tm_100 = forms.DecimalField(
        label=gettext_lazy("Exact match rate"),
        initial=0,
        min_value=0,
        max_digits=6,
        decimal_places=2,
    )
    rate_tm_fuzzy = forms.DecimalField(
        label=gettext_lazy("Fuzzy match rate"),
        initial=50,
        min_value=0,
        max_digits=6,
        decimal_places=2,
    )
    rate_repetition = forms.DecimalField(
        label=gettext_lazy("Repetition rate"),
        initial=0,
        min_value=0,
        max_digits=6,
        decimal_places=2,
    )

    def __init__(self, scope: ReportScope, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(*(Field(field) for field in self.layout_fields))
        self.fields["language"].choices = get_report_language_choices(scope)


class TranslatorWorkReportsForm(forms.Form):
    period = DateRangeField(label=gettext_lazy("Report period"), required=True)
    language = forms.ChoiceField(
        label=gettext_lazy("Language"),
        choices=[("", gettext_lazy("All languages"))],
        required=False,
    )
    min_changes = forms.IntegerField(
        label=gettext_lazy("Minimum changes per day"), initial=5, min_value=0
    )
    max_changes = forms.IntegerField(
        label=gettext_lazy("Maximum changes per day"), initial=1000, min_value=1
    )
    max_words = forms.IntegerField(
        label=gettext_lazy("Maximum source words per day"), initial=10000, min_value=1
    )

    def __init__(self, scope: ReportScope, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.fields["language"].choices = get_report_language_choices(scope)

    def clean(self):
        cleaned = super().clean() or {}
        minimum = cleaned.get("min_changes")
        maximum = cleaned.get("max_changes")
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValidationError(
                gettext("Minimum changes can not exceed maximum changes.")
            )
        return cleaned


class CleanRepoMixin(forms.Form):
    request: AuthenticatedHttpRequest

    def has_ssh_host_key_error(self) -> bool:
        return self.has_error("repo", "ssh_host_key")

    def clean_repo(self) -> str | None:
        repo = self.cleaned_data.get("repo")
        if repo:
            validate_repository_link(self.request.user, repo)
        return repo


class SettingsBaseForm(CleanRepoMixin, forms.ModelForm):
    """Component base form."""

    class Meta:
        model = Component
        # ruff: ignore[mutable-class-default]
        fields: list[str] = []

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.request = request
        self.helper = FormHelper()
        self.helper.form_tag = False


InheritedSettingsScope = Literal["workspace", "project", "category"]


def get_inherited_settings_label(parent_scope: InheritedSettingsScope) -> str:
    if parent_scope == "workspace":
        return gettext("Inherit from workspace")
    if parent_scope == "project":
        return gettext("Inherit from project")
    return gettext("Inherit from category")


class InheritedSettingsFormMixin(forms.ModelForm):
    _inherited_setting_fields: set[str]
    _inherited_setting_restore_values: dict[str, Any]

    def is_inheritance_enabled(self, inherit_field: str) -> bool:
        if not self.is_bound:
            return bool(getattr(self.instance, inherit_field, False))
        field = self.fields[inherit_field]
        value = field.widget.value_from_datadict(
            self.data, self.files, self.add_prefix(inherit_field)
        )
        return bool(field.clean(value))

    def get_inherited_setting_value(
        self, field_name: str
    ) -> str | Language | list[str] | None:
        instance = self.instance
        if isinstance(instance, Project) and instance.workspace_id is not None:
            return getattr(instance.workspace, field_name)
        if isinstance(instance, Category):
            return instance.settings_parent.get_effective_setting(field_name)
        if isinstance(instance, Component):
            if instance.category_id is not None:
                category = instance.category
                if category is None:
                    msg = "Category ID exists without a category"
                    raise RuntimeError(msg)
                return category.get_effective_setting(field_name)
            return instance.project.get_effective_setting(field_name)
        return instance.get_effective_setting(field_name)

    def setup_inherited_setting_values(self, field_name: str) -> None:
        field = self.fields[field_name]
        inherited_value = self.get_inherited_setting_value(field_name)
        override_value = getattr(self.instance, field_name)
        inherited_value = field.prepare_value(inherited_value)
        override_value = field.prepare_value(override_value)
        field.widget.attrs["data-inherited-value"] = (
            "" if inherited_value is None else inherited_value
        )
        field.widget.attrs["data-override-value"] = (
            "" if override_value is None else override_value
        )

    def setup_inherited_settings(
        self, parent_scope: InheritedSettingsScope, *, has_parent: bool
    ) -> None:
        setup_message_setting_site_defaults(self.fields)
        self._inherited_setting_fields = set()
        for field_name in INHERITABLE_COMPONENT_SETTINGS:
            inherit_field = get_inherit_field_name(field_name)
            if inherit_field not in self.fields:
                continue
            self.fields[inherit_field].label = get_inherited_settings_label(
                parent_scope
            )
            if not has_parent:
                self.fields[inherit_field].initial = False
                self.fields[inherit_field].widget = forms.HiddenInput()
                continue
            if field_name in self.fields:
                self._inherited_setting_fields.add(field_name)
                self.setup_inherited_setting_values(field_name)
            if not self.is_inheritance_enabled(inherit_field):
                continue
            if field_name in self.fields:
                field = self.fields[field_name]
                effective_value = self.get_inherited_setting_value(field_name)
                self.initial[field_name] = effective_value
                field.initial = effective_value
                field.disabled = True
                note = gettext(
                    "Inherited value is shown. Disable inheritance to edit the stored override."
                )
                field.help_text = (
                    format_html("{} {}", field.help_text, note)
                    if field.help_text
                    else note
                )

    def preserve_inherited_values(self) -> None:
        self._inherited_setting_restore_values = {}
        for field_name in self._inherited_setting_fields:
            if (
                self.cleaned_data.get(get_inherit_field_name(field_name))
                and field_name in self.cleaned_data
            ):
                stored_value = getattr(self.instance, field_name)
                validate_with_effective_value = (
                    field_name == "license"
                    and self.fields[field_name].required
                    and not stored_value
                )
                if validate_with_effective_value:
                    self._inherited_setting_restore_values[field_name] = stored_value
                else:
                    self.cleaned_data[field_name] = stored_value

    def restore_inherited_values(self) -> None:
        for field_name, value in getattr(
            self, "_inherited_setting_restore_values", {}
        ).items():
            setattr(self.instance, field_name, value)

    def _post_clean(self) -> None:
        try:
            super()._post_clean()  # type: ignore[misc]
        finally:
            self.restore_inherited_values()


def setup_message_setting_site_defaults(fields: dict[str, forms.Field]) -> None:
    for field_name in COMPONENT_MESSAGE_SETTINGS:
        if field_name not in fields:
            continue
        setting_name = f"DEFAULT_{field_name.upper()}"
        field = cast("SiteDefaultField", fields[field_name])
        field.site_default = True
        field.widget.attrs["data-site-default-value"] = getattr(settings, setting_name)


class SelectChecksWidget(SortedSelectMultiple):
    def __init__(self, attrs=None, choices=()) -> None:
        choices = CHECKS.get_choices()
        super().__init__(attrs=attrs, choices=choices)

    def value_from_datadict(self, data, files, name):
        value = super().value_from_datadict(data, files, name)
        if isinstance(value, str):
            return json.loads(value)
        return value

    def format_value(self, value):
        value = super().format_value(value)
        if isinstance(value, str):
            return value
        return json.dumps(value)


class SelectChecksField(forms.JSONField):
    def to_python(self, value):
        if value in self.empty_values:
            return []
        return super().to_python(value)

    def bound_data(self, data, initial):
        if data is None:
            return []
        if isinstance(data, list):
            data = json.dumps(data)
        return super().bound_data(data, initial)


class FormParamsWidget(forms.MultiWidget):
    template_name = "bootstrap5/labelled_multiwidget.html"

    def __init__(
        self,
        widgets: dict[str, forms.Widget | type[forms.Widget]],
        fields_order: list[str],
        params: Sequence[type[BaseParam]],
        subwidget_class: str,
        attrs=None,
    ) -> None:
        self.fields_order = fields_order
        self.params = params
        self.subwidget_class = subwidget_class
        super().__init__(widgets, attrs)

    def decompress(self, value: dict | str | None) -> list[Any]:
        initial_params: dict[str, Any] = {}
        for param_class in self.params:
            param = param_class()
            initial_params[param.get_identifier()] = param.get_field_kwargs().get(
                "initial"
            )
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        value = {**initial_params, **(value if isinstance(value, dict) else {})}
        return [value.get(param_name) for param_name in self.fields_order]

    def get_context(self, *args, **kwargs) -> dict[str, Any]:
        # Crispy injects `form-control` class to all subwidgets, which can conflict
        # with some of our widgets, so we need to remove it from checkboxes and selects
        for widget in self.widgets:
            classes = widget.attrs.get("class", "").split()
            if "form-control" in classes and (
                "form-check-input" in classes or "form-select" in classes
            ):
                widget.attrs["class"] = " ".join(
                    c for c in classes if c != "form-control"
                )
        context = super().get_context(*args, **kwargs)
        context["subwidget_class"] = self.subwidget_class
        return context


class FormParamsField(forms.MultiValueField):
    """Edits a dictionary of scoped parameters as one field per parameter."""

    params: Sequence[type[BaseParam]] = ()
    subwidget_class: str = "param"

    def __init__(self, encoder=None, decoder=None, **kwargs) -> None:
        fields: list[forms.Field] = []
        subwidgets: dict[str, forms.Widget | type[forms.Widget]] = {}

        self.fields_order: list[str] = []
        for param in self.params:
            field = param().get_field()
            fields.append(field)
            subwidgets[param.get_identifier()] = field.widget
            self.fields_order.append(param.get_identifier())

        widget = FormParamsWidget(
            subwidgets, self.fields_order, self.params, self.subwidget_class
        )
        super().__init__(fields, widget=widget, require_all_fields=False, **kwargs)

    def compress(self, data_list) -> dict:
        compressed_value: dict[str, Any] = {}
        if data_list:
            update_data = {
                param_name: value
                for param_name, value in zip(self.fields_order, data_list, strict=False)
                if value is not None
            }
            compressed_value.update(update_data)
        return compressed_value


class FileFormatParamsField(FormParamsField):
    params = FILE_FORMATS_PARAMS
    subwidget_class = "file-format-param"


class VCSParamsField(FormParamsField):
    params = VCS_PARAMS
    subwidget_class = "vcs-param"


class ComponentDocsMixin(FieldDocsMixin):
    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        if field.name in INHERITABLE_COMPONENT_FLAGS:
            return ("admin/workspaces", "workspace-inherited-settings")
        return ("admin/projects", f"component-{field.name.replace('_', '-')}")


class CategoryDocsMixin(FieldDocsMixin):
    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        if field.name in INHERITABLE_COMPONENT_FLAGS:
            return ("admin/workspaces", "workspace-inherited-settings")
        return ("admin/projects", "category-settings")


class ProjectDocsMixin(FieldDocsMixin):
    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        if field.name in INHERITABLE_COMPONENT_FLAGS:
            return ("admin/workspaces", "workspace-inherited-settings")
        return ("admin/projects", f"project-{field.name.replace('_', '-')}")


class ModelFieldErrorsMixin(forms.Form):
    """Surface model errors for settings outside the form."""

    def add_error(self, field: str | None, error) -> None:
        if not isinstance(error, ValidationError):
            error = ValidationError(error)
        if field is None and hasattr(error, "error_dict"):
            mapped_errors: dict[str, list[ValidationError]] = defaultdict(list)
            for name, field_errors in error.error_dict.items():
                target = name if name in self.fields else NON_FIELD_ERRORS
                mapped_errors[target].extend(field_errors)
            error = ValidationError(mapped_errors)
        super().add_error(field, error)


class HiddenFieldErrorsMixin(forms.Form):
    """Surface validation errors attached to hidden fields."""

    def full_clean(self) -> None:
        super().full_clean()
        # Hidden fields are rendered without their errors, show them on the
        # form level instead of failing with no visible explanation.
        errors = self.errors
        for name in list(errors):
            if name == NON_FIELD_ERRORS or not self[name].is_hidden:
                continue
            label = self[name].label
            messages = errors.pop(name)
            self.add_error(None, [f"{label}: {message}" for message in messages])


class SpamCheckMixin(forms.Form):
    spam_fields: ClassVar[tuple[str, ...]]
    request: AuthenticatedHttpRequest

    def clean(self) -> None:
        data = self.cleaned_data
        check_values: list[str] = [
            data[field] for field in self.spam_fields if field in data
        ]
        if is_spam(self.request, check_values):
            raise ValidationError(
                gettext("This submission has been identified as spam!")
            )


class ComponentAntispamMixin(SpamCheckMixin):
    spam_fields = ("agreement",)


class CategoryAntispamMixin(SpamCheckMixin):
    spam_fields = ("agreement",)


class ProjectAntispamMixin(SpamCheckMixin):
    spam_fields = ("web", "instructions")


def get_vcs_push_categories() -> str:
    """Return JSON mapping of VCS identifier to push behavior category."""
    categories: dict[str, str] = {}
    for identifier, cls in VCS_REGISTRY.items():
        if issubclass(cls, GitMergeRequestBase):
            categories[identifier] = "merge_request"
        elif cls.pushes_to_different_location:
            categories[identifier] = "gerrit"
        else:
            categories[identifier] = "direct"
    return json.dumps(categories)


class ComponentSettingsForm(
    InheritedSettingsFormMixin,
    SettingsBaseForm,
    ComponentDocsMixin,
    ComponentAntispamMixin,
):
    """Component settings form."""

    class Meta:
        model = Component
        fields = (
            "name",
            "report_source_bugs",
            "inherit_license",
            "license",
            "inherit_agreement",
            "agreement",
            "hide_glossary_matches",
            "allow_translation_propagation",
            "contribute_project_tm",
            "enable_suggestions",
            "suggestion_voting",
            "suggestion_autoaccept",
            "priority",
            "check_flags",
            "enforced_checks",
            "inherit_enforced_checks",
            "inherit_commit_message",
            "commit_message",
            "inherit_add_message",
            "add_message",
            "inherit_delete_message",
            "delete_message",
            "inherit_merge_message",
            "merge_message",
            "inherit_addon_message",
            "addon_message",
            "inherit_pull_message",
            "pull_message",
            "vcs",
            "vcs_params",
            "repo",
            "branch",
            "push",
            "push_branch",
            "repoweb",
            "repoweb_translations",
            "push_on_commit",
            "push_on_update",
            "commit_pending_age",
            "merge_style",
            "file_format",
            "file_format_params",
            "edit_template",
            "inherit_new_lang",
            "new_lang",
            "inherit_language_code_style",
            "language_code_style",
            "source_language",
            "new_base",
            "filemask",
            "screenshot_filemask",
            "template",
            "intermediate",
            "language_regex",
            "key_filter",
            "inherit_secondary_language",
            "secondary_language",
            "variant_regex",
            "restricted",
            "auto_lock_error",
            "manage_units",
            "is_glossary",
            "glossary_term_review",
            "glossary_color",
        )
        # ruff: ignore[mutable-class-default]
        widgets = {
            "enforced_checks": SelectChecksWidget,
            "source_language": SortedSelect,
            "secondary_language": SortedSelect,
            "language_code_style": SortedSelect,
            "license": SearchableSelect,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "enforced_checks": SelectChecksField,
            "file_format_params": FileFormatParamsField,
            "vcs_params": VCSParamsField,
            "check_flags": FlagField,
        }

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(request, *args, **kwargs)
        parent_scope: InheritedSettingsScope = (
            "category" if self.instance.category_id else "project"
        )
        self.setup_inherited_settings(parent_scope, has_parent=True)
        restricted_permission = request.user.has_perm(
            "billing:component.permissions", self.instance
        )
        if not restricted_permission:
            self.fields["restricted"].disabled = True
            self.fields["restricted"].help_text = getattr(
                restricted_permission,
                "reason",
                gettext("You do not have permission to change restricted access."),
            )
        self.helper.layout = Layout(
            TabHolder(
                Tab(
                    gettext("Basic"),
                    Fieldset(
                        gettext("Name"),
                        "name",
                        ContextDiv(
                            template="snippets/settings-organize.html",
                            context={
                                "object": self.instance,
                                "type": "component",
                            },
                        ),
                    ),
                    Fieldset(
                        gettext("License"),
                        InheritedSetting("license"),
                        InheritedSetting("agreement"),
                    ),
                    Fieldset(gettext("Upstream links"), "report_source_bugs"),
                    Fieldset(
                        gettext("Listing and access"),
                        "priority",
                        "restricted",
                    ),
                    Fieldset(
                        gettext("Glossary"),
                        "is_glossary",
                        "glossary_term_review",
                        "glossary_color",
                    ),
                    css_id="basic",
                ),
                Tab(
                    gettext("Translation"),
                    Fieldset(
                        gettext("Suggestions"),
                        "enable_suggestions",
                        "suggestion_voting",
                        "suggestion_autoaccept",
                    ),
                    Fieldset(
                        gettext("Translation settings"),
                        "hide_glossary_matches",
                        "allow_translation_propagation",
                        "contribute_project_tm",
                        "manage_units",
                        "check_flags",
                        "variant_regex",
                        InheritedSetting("enforced_checks"),
                        InheritedSetting("secondary_language"),
                    ),
                    css_id="translation",
                ),
                Tab(
                    gettext("Version control"),
                    Fieldset(
                        gettext("Locations"),
                        Div(template="trans/repo_help.html"),
                        "vcs",
                        "repo",
                        "branch",
                        "push",
                        "push_branch",
                        ContextDiv(
                            template="trans/vcs_push_help.html",
                            context={"vcs_push_categories": get_vcs_push_categories()},
                        ),
                        "repoweb",
                        "repoweb_translations",
                    ),
                    Fieldset(
                        gettext("Version control settings"),
                        "vcs_params",
                        "push_on_commit",
                        "push_on_update",
                        "commit_pending_age",
                        "merge_style",
                        "auto_lock_error",
                    ),
                    css_id="vcs",
                ),
                Tab(
                    gettext("Commit messages"),
                    ContextDiv(
                        template="trans/messages_help.html",
                        context={"user": request.user},
                    ),
                    InheritedSetting("commit_message"),
                    InheritedSetting("add_message"),
                    InheritedSetting("delete_message"),
                    InheritedSetting("merge_message"),
                    InheritedSetting("addon_message"),
                    InheritedSetting("pull_message"),
                    css_id="messages",
                ),
                Tab(
                    gettext("Files"),
                    Fieldset(
                        gettext("Translation files"),
                        "file_format",
                        "filemask",
                        "language_regex",
                        "key_filter",
                        "source_language",
                        "file_format_params",
                    ),
                    Fieldset(
                        gettext("Monolingual translations"),
                        "template",
                        "edit_template",
                        "intermediate",
                    ),
                    Fieldset(
                        gettext("Adding new languages"),
                        "new_base",
                        InheritedSetting("new_lang"),
                        InheritedSetting("language_code_style"),
                    ),
                    Fieldset(
                        gettext("Screenshots"),
                        "screenshot_filemask",
                    ),
                    css_id="files",
                ),
                template="layout/pills.html",
            )
        )
        vcses = VCS_REGISTRY.allowed_component_vcs_choices(self.instance.vcs)
        vcs_field = cast("forms.ChoiceField", self.fields["vcs"])
        vcs_choices = cast("list[tuple[str, object]]", vcs_field.choices)
        vcs_field.choices = [choice for choice in vcs_choices if choice[0] in vcses]
        vcs_backend = VCS_REGISTRY.get(self.instance.vcs)
        if vcs_backend is not None and vcs_backend.component_lock_fields:
            # Integration-backed repository settings are managed by the
            # provider import flow; editing them would break authentication.
            for locked_field in vcs_backend.component_lock_fields:
                if locked_field in self.fields:
                    self.fields[locked_field].disabled = True
            for cleared_field in vcs_backend.component_clear_fields:
                if cleared_field in self.fields:
                    self.initial[cleared_field] = ""
                    self.fields[cleared_field].initial = ""
        self.patch_unlinking_linked_repository_settings()
        self.patch_linked_repository_settings()

    def changes_sensitive_access(self) -> bool:
        return changes_component_sensitive_access(self, self.request.user)

    def clean_variant_regex(self) -> str:
        value = self.cleaned_data["variant_regex"]
        if value != self.instance.variant_regex:
            validate_variant_regex(value)
        return value

    def get_linked_repository_component(self) -> Component | None:
        repo = self.data.get("repo") if self.is_bound else self.instance.repo
        component = get_accessible_repository_link(self.request.user, repo)
        if component is None or not self.request.user.has_perm("vcs.view", component):
            return None
        return component

    def patch_unlinking_linked_repository_settings(self) -> None:
        if not self.is_bound or not self.instance.is_repo_link:
            return

        repo = self.data.get("repo") or ""
        if is_repo_link(repo):
            return

        data = copy_form_data(self.data)
        for field_name in Component.LINKED_REPOSITORY_SETTINGS:
            if field_name not in data:
                data[field_name] = self.fields[field_name].prepare_value(
                    getattr(self.instance, field_name)
                )
        self.data = data

    def patch_linked_repository_settings(self) -> None:
        linked_component = self.get_linked_repository_component()
        if linked_component is None:
            return

        inherited_note = Component.LINKED_REPOSITORY_SETTING_MESSAGE
        for field_name in Component.LINKED_REPOSITORY_SETTINGS:
            field = self.fields[field_name]
            effective_value = getattr(linked_component, field_name)
            self.initial[field_name] = effective_value
            field.initial = effective_value
            field.disabled = True
            if field.help_text:
                field.help_text = format_html("{} {}", field.help_text, inherited_note)
            else:
                field.help_text = inherited_note

    def clean(self) -> None:
        super().clean()
        data = self.cleaned_data
        clean_integration_component_data(self, data, vcs=self.instance.vcs)

        repo = data.get("repo") or ""
        if is_repo_link(repo):
            for field_name in Component.LINKED_REPOSITORY_SETTINGS:
                data[field_name] = getattr(self.instance, field_name)

        if "file_format_params" in data and "file_format" in data:
            data["file_format_params"] = strip_unused_file_format_params(
                data["file_format"], data["file_format_params"]
            )
        if "vcs_params" in data:
            data["vcs_params"] = strip_unused_vcs_params(
                data.get("vcs") or self.instance.vcs, data["vcs_params"]
            )
        self.preserve_inherited_values()


class ComponentCreateForm(
    HiddenFieldErrorsMixin,
    InheritedSettingsFormMixin,
    SettingsBaseForm,
    ComponentDocsMixin,
    ComponentAntispamMixin,
):
    """Component creation form."""

    CREATE_INHERITABLE_SETTINGS: ClassVar[tuple[str, ...]] = (
        "license",
        "new_lang",
        "language_code_style",
        "enforced_checks",
    )

    detected_license = forms.CharField(required=False, widget=forms.HiddenInput)
    repository_redirect_proof = forms.CharField(
        required=False,
        widget=forms.HiddenInput,
    )
    source_component = forms.ModelChoiceField(
        queryset=Component.objects.none(),
        required=False,
        widget=forms.HiddenInput(),
    )

    class Meta:
        model = Component
        # ruff: ignore[mutable-class-default]
        fields = [
            "project",
            "category",
            "name",
            "slug",
            "vcs",
            "vcs_params",
            "repo",
            "branch",
            "push",
            "push_branch",
            "repoweb",
            "repoweb_translations",
            "file_format",
            "file_format_params",
            "filemask",
            "template",
            "edit_template",
            "intermediate",
            "inherit_new_lang",
            "new_lang",
            "new_base",
            "inherit_license",
            "license",
            "inherit_language_code_style",
            "language_code_style",
            "language_regex",
            "key_filter",
            "source_language",
            "is_glossary",
        ]
        # ruff: ignore[mutable-class-default]
        widgets = {
            "source_language": SortedSelect,
            "language_code_style": SortedSelect,
            "license": SearchableSelect,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "file_format_params": FileFormatParamsField,
            "vcs_params": VCSParamsField,
        }

    def __init__(
        self, request: AuthenticatedHttpRequest, *args, source_query=None, **kwargs
    ) -> None:
        source_component = None
        if source_query is None:
            source_query = request.GET
        if (
            source_component_text := source_query.get("source_component")
        ) and "file_format" in kwargs["initial"]:
            try:
                source_component_id = int(source_component_text)
            except (TypeError, ValueError):
                source_component_id = None
            if source_component_id is not None:
                source_component = (
                    Component.objects.filter_access(request.user)
                    .filter(pk=source_component_id)
                    .first()
                )
        if (
            source_component is not None
            and "file_format" in kwargs["initial"]
            and source_component.file_format_params
        ):
            supported_params = {
                param.get_identifier()
                for param in get_params_for_file_format(
                    kwargs["initial"]["file_format"]
                )
            }
            source_file_format_params = {
                k: v
                for k, v in source_component.file_format_params.items()
                if k in supported_params
            }
            initial_file_format_params = kwargs["initial"].get("file_format_params", {})
            if not isinstance(initial_file_format_params, dict):
                initial_file_format_params = {}
            kwargs["initial"]["file_format_params"] = {
                **source_file_format_params,
                **initial_file_format_params,
            }
        super().__init__(request, *args, **kwargs)
        self.setup_create_inherited_settings()
        self.helper.layout = Layout(
            "project",
            "category",
            "name",
            "slug",
            "vcs",
            "repo",
            "branch",
            "push",
            "push_branch",
            ContextDiv(
                template="trans/vcs_push_help.html",
                context={"vcs_push_categories": get_vcs_push_categories()},
            ),
            "vcs_params",
            "repoweb",
            "repoweb_translations",
            "file_format",
            "file_format_params",
            "filemask",
            "template",
            "edit_template",
            "intermediate",
            InheritedSetting("new_lang"),
            "new_base",
            InheritedSetting("license"),
            InheritedSetting("language_code_style"),
            "language_regex",
            "key_filter",
            "source_language",
            "is_glossary",
            "detected_license",
            "repository_redirect_proof",
            "source_component",
        )

    def get_selected_parent(self) -> Project | Category | None:
        category = self.get_selected_model("category", Category)
        if category is not None:
            return category
        return self.get_selected_model("project", Project)

    def get_selected_model(self, field_name: str, model: type[Project | Category]):
        if self.is_bound:
            value = self.data.get(self.add_prefix(field_name))
        else:
            value = self.initial.get(field_name)
        if isinstance(value, model):
            value = value.pk
        if not value:
            return None
        try:
            projects = get_creation_projects(self.request.user)
            if model is Project:
                return projects.filter(pk=value).first()
            return Category.objects.filter(pk=value, project__in=projects).first()
        except (TypeError, ValueError):
            return None

    def setup_create_inherited_settings(self) -> None:
        parent = self.get_selected_parent()
        parent_scope: InheritedSettingsScope
        if isinstance(parent, Category):
            self.instance.category = parent
            self.instance.project = parent.project
            parent_scope = "category"
        elif isinstance(parent, Project):
            self.instance.project = parent
            parent_scope = "project"
        else:
            parent_scope = "project"

        for field_name in self.CREATE_INHERITABLE_SETTINGS:
            if field_name in self.initial:
                setattr(self.instance, field_name, self.initial[field_name])
            inherit_field = get_inherit_field_name(field_name)
            if inherit_field not in self.fields:
                continue
            if inherit_field in self.initial:
                setattr(
                    self.instance,
                    inherit_field,
                    self.fields[inherit_field].clean(self.initial[inherit_field]),
                )

        detected_license = self.initial.get("detected_license")
        if (
            parent is not None
            and detected_license
            and detected_license == self.initial.get("license")
        ):
            inherit_license = detected_license == self.get_inherited_setting_value(
                "license"
            )
            self.initial["inherit_license"] = inherit_license
            self.instance.inherit_license = inherit_license
        elif (
            not self.is_bound
            and "inherit_license" not in self.initial
            and (parent is None or not self.get_inherited_setting_value("license"))
        ):
            self.initial["inherit_license"] = False
            self.instance.inherit_license = False

        self.setup_inherited_settings(parent_scope, has_parent=parent is not None)

    def disables_inheritance_for_explicit_setting(self, field: str) -> bool:
        inherit_field = get_inherit_field_name(field)
        if self.cleaned_data.get(inherit_field):
            return False
        if inherit_field in self.cleaned_data:
            return True
        if self.is_bound and self.add_prefix(field) in self.data:
            return True
        if field in self.changed_data:
            return True
        return field == "license" and self.cleaned_data.get(
            "detected_license"
        ) == self.cleaned_data.get("license")

    def clean(self) -> None:
        super().clean()
        data = self.cleaned_data
        clean_integration_component_data(self, data)

        if "file_format_params" in data and "file_format" in data:
            data["file_format_params"] = strip_unused_file_format_params(
                data["file_format"], data["file_format_params"]
            )
        if "vcs_params" in data:
            data["vcs_params"] = strip_unused_vcs_params(
                data.get("vcs") or self.instance.vcs, data["vcs_params"]
            )
        self.preserve_inherited_values()
        repository_redirect_change = get_repository_redirect_change(
            self.request,
            data,
        )
        if repository_redirect_change is not None:
            self.instance.repository_redirect_changes = [repository_redirect_change]
        for field in ("license", "new_lang", "language_code_style", "enforced_checks"):
            if self.disables_inheritance_for_explicit_setting(field):
                setattr(self.instance, get_inherit_field_name(field), False)


class ComponentNameForm(
    HiddenFieldErrorsMixin, ComponentDocsMixin, ComponentAntispamMixin
):
    name = forms.CharField(
        label=Component.name.field.verbose_name,
        max_length=COMPONENT_NAME_LENGTH,
        help_text=Component.name.field.help_text,
    )
    slug = forms.SlugField(
        label=Component.slug.field.verbose_name,
        max_length=COMPONENT_NAME_LENGTH,
        help_text=Component.slug.field.help_text,
    )
    is_glossary = forms.BooleanField(
        label=Component.is_glossary.field.verbose_name,
        help_text=Component.is_glossary.field.help_text,
        required=False,
    )

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.request = request


class ComponentSelectForm(ComponentNameForm):
    component = forms.ModelChoiceField(
        queryset=Component.objects.none(),
        label=gettext_lazy("Component"),
        help_text=gettext_lazy("Select an existing component configuration to copy."),
    )

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        if "instance" in kwargs:
            kwargs.pop("instance")
        if "auto_id" not in kwargs:
            kwargs["auto_id"] = "id_existing_%s"
        super().__init__(request, *args, **kwargs)


class ComponentBranchForm(ComponentSelectForm):
    branch = forms.ChoiceField(label=gettext_lazy("Repository branch"))

    instance = None

    def __init__(self, *args, **kwargs) -> None:
        kwargs["auto_id"] = "id_branch_%s"
        super().__init__(*args, **kwargs)

    def clean_component(self):
        component = self.cleaned_data["component"]
        if not check_rate_limit("component_branches", self.request):
            raise ValidationError(
                gettext("Too many branch requests. Please try again later.")
            )
        try:
            branches = get_component_branches(component)
        except RepositoryError as error:
            raise ValidationError(
                gettext("Could not load repository branches. Please try again.")
            ) from error
        cast("forms.ChoiceField", self.fields["branch"]).choices = [
            (branch, branch) for branch in branches
        ]
        return component

    def clean(self) -> None:
        form_fields = ("branch", "slug", "name")
        data = self.cleaned_data
        component = data.get("component")
        if not component or any(field not in data for field in form_fields):
            return
        kwargs = model_to_dict(component, exclude=["id", "links"])
        # We need an object, not integer here
        kwargs["source_language"] = component.source_language
        kwargs["project"] = component.project
        kwargs["category"] = component.category
        for field in form_fields:
            kwargs[field] = data[field]
        self.instance = Component(**kwargs)
        try:
            self.instance.full_clean()
        except ValidationError as error:
            # Can not raise directly, as this will contain errors
            # from fields not present here
            result: dict[str, list[str]] = {NON_FIELD_ERRORS: []}
            for key, value in error.message_dict.items():
                if key in self.fields:
                    result[key] = value
                else:
                    result[NON_FIELD_ERRORS].extend(value)
            raise ValidationError(error.messages) from error


class ManagedProjectFormMixin:
    request: AuthenticatedHttpRequest
    cleaned_data: dict[str, Any]

    def clean_project(self) -> Project:
        project = self.cleaned_data["project"]
        if not self.request.user.has_perm("project.edit", project):
            raise ValidationError(
                gettext("You do not have permission to edit this project.")
            )
        return project


def validate_restricted_project_move(
    instance: Component | Category, project: Project, user: User
) -> None:
    """Keep restricted content out of projects with public-only billing plans."""
    if project.pk == instance.project_id or user.is_superuser:
        return
    # Avoid an import cycle between auth permissions and translation forms.
    from weblate.auth.permissions import billing_plan_allows_access_control  # ruff: ignore[import-outside-top-level]

    if billing_plan_allows_access_control(project):
        return
    restricted = (
        instance.restricted
        if isinstance(instance, Component)
        else instance.all_components.filter(restricted=True).exists()
    )
    if restricted:
        raise ValidationError(
            gettext(
                "The target project's billing plan does not allow restricted components."
            )
        )


class ComponentProjectForm(ManagedProjectFormMixin, ComponentNameForm):
    project = forms.ModelChoiceField(
        queryset=Project.objects.none(), label=gettext_lazy("Project")
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.all(),
        label=gettext_lazy("Category"),
        widget=forms.HiddenInput,
        blank=True,
        required=False,
    )
    source_language = forms.ModelChoiceField(
        widget=SortedSelect,
        label=Component.source_language.field.verbose_name,
        help_text=Component.source_language.field.help_text,
        queryset=Language.objects.all(),
    )
    instance: Project

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        if "instance" in kwargs:
            kwargs.pop("instance")
        super().__init__(request, *args, **kwargs)
        # It might be overridden based on preset project
        self.fields["source_language"].initial = Language.objects.default_language
        self.request = request
        self.helper = FormHelper()
        self.helper.form_tag = False

    def clean(self) -> None:
        if "project" not in self.cleaned_data:
            return

        project = self.cleaned_data["project"]
        name = self.cleaned_data.get("name", "")
        slug = self.cleaned_data.get("slug", "")
        category = self.cleaned_data.get("category")

        fake = Component(project=project, category=category, name=name, slug=slug)
        fake.clean_unique_together()
        # Check if category is from this project
        fake.clean_category()


class ComponentScratchCreateForm(ComponentProjectForm):
    file_format = forms.ChoiceField(
        label=gettext_lazy("File format"),
        initial="po-mono",
        choices=FILE_FORMATS.get_choices(
            cond=lambda x: (
                bool(x.empty_file_template) or issubclass(x, BilingualUpdateMixin)
            )
        ),
    )
    file_format_params = FileFormatParamsField()

    def __init__(self, *args, **kwargs) -> None:
        kwargs["auto_id"] = "id_scratchcreate_%s"
        super().__init__(*args, **kwargs)


class ComponentZipCreateForm(ComponentProjectForm):
    zipfile = forms.FileField(
        label=gettext_lazy("ZIP file containing translations"),
        validators=[
            validate_component_zip_upload_size,
            FileExtensionValidator(allowed_extensions=["zip"]),
        ],
        widget=forms.FileInput(attrs={"accept": ".zip,application/zip"}),
    )

    # ruff: ignore[mutable-class-default]
    field_order = [
        "zipfile",
        "project",
        "name",
        "slug",
    ]

    def __init__(self, *args, **kwargs) -> None:
        kwargs["auto_id"] = "id_zipcreate_%s"
        super().__init__(*args, **kwargs)


class ComponentDocCreateForm(ComponentProjectForm):
    docfile = forms.FileField(
        label=gettext_lazy("Document to translate"),
        validators=[validate_translation_upload_size, validate_file_extension],
    )

    target_language = forms.ModelChoiceField(
        widget=SortedSelect,
        label=gettext_lazy("Target language"),
        help_text=gettext_lazy("Target language of the document for bilingual files"),
        queryset=Language.objects.all(),
        required=False,
    )
    # ruff: ignore[mutable-class-default]
    field_order = [
        "docfile",
        "project",
        "name",
        "slug",
    ]

    def __init__(self, *args, **kwargs) -> None:
        kwargs["auto_id"] = "id_doccreate_%s"
        super().__init__(*args, **kwargs)


class ComponentInitCreateForm(
    ModelFieldErrorsMixin, CleanRepoMixin, ComponentProjectForm
):
    """Component creation form."""

    vcs = forms.ChoiceField(
        label=Component.vcs.field.verbose_name,
        help_text=Component.vcs.field.help_text,
        choices=VCS_REGISTRY.get_choices(exclude={"local"}),
        initial=settings.DEFAULT_VCS,
    )
    repo = forms.CharField(
        label=Component.repo.field.verbose_name,
        max_length=REPO_LENGTH,
        help_text=Component.repo.field.help_text,
    )
    branch = forms.CharField(
        label=Component.branch.field.verbose_name,
        max_length=BRANCH_LENGTH,
        help_text=Component.branch.field.help_text,
        required=False,
    )
    repository_redirect_proof = forms.CharField(
        required=False,
        widget=forms.HiddenInput,
    )
    instance: Component  # type: ignore[assignment]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Integration-backed backends are selected by provider import flows,
        # not manually from the generic VCS chooser.
        allowed = VCS_REGISTRY.allowed_component_vcs_choices()
        vcs_field = cast("forms.ChoiceField", self.fields["vcs"])
        vcs_choices = cast("list[tuple[str, object]]", vcs_field.choices)
        vcs_field.choices = [choice for choice in vcs_choices if choice[0] in allowed]

    def clean_instance(self, data) -> None:
        params = copy.copy(data)
        for field in (
            "detected_license",
            "discovery",
            "repository_redirect_proof",
            "source_component",
        ):
            params.pop(field, None)

        original_repo = params.get("repo")
        instance = Component(**params)
        instance.clean_fields(
            exclude=(
                "filemask",
                "screenshot_filemask",
                "template",
                "file_format",
                "license",
            )
        )
        instance.validate_unique()
        instance.clean_unique_together()
        instance.clean_repo()
        if original_repo != instance.repo:
            data["repository_redirect_proof"] = create_repository_redirect_proof(
                self.request,
                data,
                original_repo,
                instance.repo,
            )
            data["repo"] = instance.repo
        instance.clean_category()
        self.instance = instance

        # Create linked repos automatically
        repo = instance.suggest_repo_link()
        try:
            linked_component = (
                Component.objects.get_linked(repo) if repo is not None else None
            )
        except (Component.DoesNotExist, Component.MultipleObjectsReturned):
            linked_component = None
        if linked_component is not None and self.request.user.has_perm(
            "component.edit", linked_component
        ):
            data["repo"] = repo
            data["branch"] = ""
            self.clean_instance(data)

    def clean(self) -> None:
        if not clean_integration_component_data(self, self.cleaned_data):
            return
        self.clean_instance(self.cleaned_data)


class ComponentDiscoverForm(ComponentInitCreateForm):
    discovery = forms.ChoiceField(
        label=gettext_lazy("Choose translation files to import"),
        choices=[("manual", gettext_lazy("Specify configuration manually"))],
        required=True,
        widget=forms.RadioSelect,
    )
    filemask = forms.CharField(
        label=Component.filemask.field.verbose_name,
        max_length=FILENAME_LENGTH,
        required=False,
        widget=forms.HiddenInput,
    )
    template = forms.CharField(
        label=Component.template.field.verbose_name,
        max_length=FILENAME_LENGTH,
        required=False,
        widget=forms.HiddenInput,
    )

    def render_choice(self, value: DiscoveryResult) -> str:
        context: dict[str, object] = dict(self.get_discovery_data(value))
        try:
            format_cls = FILE_FORMATS[cast("str", context["file_format"])]
            context["file_format_name"] = format_cls.name
            context["valid"] = True
        except KeyError:
            context["file_format_name"] = context["file_format"]
            context["valid"] = False
        context["origin"] = value.meta["origin"]
        return render_to_string("trans/discover-choice.html", context)

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(request, *args, **kwargs)
        # Hide all fields with exception of discovery
        for field, value in self.fields.items():
            if field == "discovery":
                continue
            value.widget = forms.HiddenInput()
        # Allow all VCS now (to handle zip file upload case)
        self.fields["vcs"].choices = VCS_REGISTRY.get_choices()
        self.discovered = self.perform_discovery(request, kwargs)
        # Can not use .extend here as it does not update widget
        self.fields["discovery"].choices += [
            (i, self.render_choice(value)) for i, value in enumerate(self.discovered)
        ]

    def perform_discovery(self, request: AuthenticatedHttpRequest, kwargs):
        self.discovery_truncated = False
        if "data" in kwargs and "create_discovery" in request.session:
            self.discovery_truncated = request.session.get(
                "create_discovery_truncated", False
            )
            discovered = []
            for i, data in enumerate(request.session["create_discovery"]):
                item = DiscoveryResult(data)
                item.meta = request.session["create_discovery_meta"][i]
                discovered.append(item)
            return discovered
        try:
            self.clean_instance(kwargs["initial"])
            initial_discovered = self.discover()
            discovered = initial_discovered or self.discover(eager=True)
        except ValidationError:
            discovered = []
        else:
            self.discovery_truncated = (
                initial_discovered.truncated or discovered.truncated
            )
        request.session["create_discovery"] = [x.data for x in discovered]
        request.session["create_discovery_meta"] = [x.meta for x in discovered]
        request.session["create_discovery_truncated"] = self.discovery_truncated
        return discovered

    def discover(self, eager: bool = False):
        return discover(
            self.instance.full_path,
            source_language=self.instance.source_language.code,
            eager=eager,
            hint=self.instance.filemask,
        )

    @staticmethod
    def get_discovery_data(value: DiscoveryResult) -> dict[str, Any]:
        data = dict(cast("dict[str, Any]", value.match))
        file_format = data.get("file_format")
        file_format_params = data.get("file_format_params")

        if file_format_params is None:
            return data
        if not isinstance(file_format, str) or not isinstance(file_format_params, dict):
            data.pop("file_format_params", None)
            return data
        data["file_format_params"] = strip_unused_file_format_params(
            file_format,
            cast("FileFormatParams", file_format_params.copy()),
        )
        return data

    def clean(self) -> None:
        super().clean()
        discovery = self.cleaned_data.get("discovery")
        if discovery and discovery != "manual":
            self.cleaned_data.update(
                self.get_discovery_data(self.discovered[int(discovery)])
            )


class ComponentRenameForm(
    ModelFieldErrorsMixin, ManagedProjectFormMixin, SettingsBaseForm, ComponentDocsMixin
):
    """Component rename form."""

    class Meta:
        model = Component
        # ruff: ignore[mutable-class-default]
        fields = ["name", "slug", "project", "category"]
        # ruff: ignore[mutable-class-default]
        widgets = {
            "project": SortedSearchableSelect,
            "category": SortedSearchableSelect,
        }

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(request, *args, **kwargs)
        self.fields["project"].queryset = Project.objects.filter(
            Q(pk=self.instance.project_id)
            | Q(pk__in=request.user.accessible_managed_projects)
        )
        self.fields["category"].queryset = self.instance.project.category_set.all()

    def clean_project(self) -> Project:
        # The rename view checks source and destination project permissions
        # after it can distinguish a name change from a storage path change.
        project = self.cleaned_data["project"]
        validate_restricted_project_move(self.instance, project, self.request.user)
        return project


class ComponentLinkAddForm(ManagedProjectFormMixin, forms.Form):
    """Form for sharing a component into a project with an optional category."""

    project = forms.ModelChoiceField(
        queryset=Project.objects.none(),
        widget=SortedSelect,
        label=gettext_lazy("Project"),
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        required=False,
        empty_label="---------",
        widget=SortedSelect,
        label=gettext_lazy("Category"),
    )

    def __init__(
        self,
        *args,
        request: AuthenticatedHttpRequest | None = None,
        component: Component | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        if request is not None:
            self.request = request
        if request and component:
            managed = request.user.accessible_managed_projects.exclude(
                pk=component.project_id
            )
            self.fields["project"].queryset = managed
            self.fields["category"].queryset = Category.objects.filter(
                project__in=managed
            ).order()
            # Build project -> categories map for dynamic JS filtering
            categories = Category.objects.filter(project__in=managed).select_related(
                "category", "project"
            )
            mapping: dict[int, list[dict]] = defaultdict(list)
            for cat in categories:
                mapping[cat.project_id].append({"id": cat.id, "name": str(cat)})
            prefix = kwargs.get("prefix", "")
            target_id = f"#id_{prefix}-category" if prefix else "#id_category"
            self.fields["project"].widget.attrs["data-link-category-select"] = target_id
            self.fields["project"].widget.attrs["data-link-category-map"] = json.dumps(
                mapping
            )

    def clean(self):
        cleaned_data = super().clean() or {}
        project = cleaned_data.get("project")
        category = cleaned_data.get("category")
        if project and category and category.project != project:
            self.add_error(
                "category",
                gettext("The category does not belong to the selected project."),
            )
        return cleaned_data


class ComponentLinkCategoryForm(forms.Form):
    """Form for updating the category of an existing component link."""

    project_name: str
    can_categorize: bool

    link_id = forms.IntegerField(widget=forms.HiddenInput)
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        required=False,
        empty_label="---------",
        widget=SortedSelect(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, project=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if project:
            self.fields["category"].queryset = Category.objects.filter(
                project=project
            ).order()


class CategoryRenameForm(ManagedProjectFormMixin, SettingsBaseForm):
    """Category rename form."""

    class Meta:
        model = Category
        # ruff: ignore[mutable-class-default]
        fields = ["name", "slug", "project", "category"]
        # ruff: ignore[mutable-class-default]
        widgets = {
            "project": SortedSearchableSelect,
            "category": SortedSearchableSelect,
        }

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(request, *args, **kwargs)
        self.fields["project"].queryset = request.user.accessible_managed_projects
        self.fields["category"].queryset = self.instance.project.category_set.exclude(
            pk=self.instance.pk
        )

    def clean_project(self) -> Project:
        project = super().clean_project()
        validate_restricted_project_move(self.instance, project, self.request.user)
        return project


class AddCategoryForm(SettingsBaseForm):
    class Meta:
        model = Category
        # ruff: ignore[mutable-class-default]
        fields = ["name", "slug"]

    def __init__(
        self, request: AuthenticatedHttpRequest, parent, *args, **kwargs
    ) -> None:
        self.parent = parent
        super().__init__(request, *args, **kwargs)

    def clean(self) -> None:
        if isinstance(self.parent, Category):
            self.instance.category = self.parent
            self.instance.project = self.parent.project
        else:
            self.instance.project = self.parent
        super().clean()


class CategorySettingsForm(
    InheritedSettingsFormMixin,
    SettingsBaseForm,
    CategoryDocsMixin,
    CategoryAntispamMixin,
):
    """Category settings form."""

    class Meta:
        model = Category
        fields = (
            "name",
            "inherit_license",
            "license",
            "inherit_agreement",
            "agreement",
            "check_flags",
            "enforced_checks",
            "inherit_enforced_checks",
            "inherit_secondary_language",
            "secondary_language",
            "inherit_new_lang",
            "new_lang",
            "inherit_language_code_style",
            "language_code_style",
            "inherit_commit_message",
            "commit_message",
            "inherit_add_message",
            "add_message",
            "inherit_delete_message",
            "delete_message",
            "inherit_merge_message",
            "merge_message",
            "inherit_addon_message",
            "addon_message",
            "inherit_pull_message",
            "pull_message",
        )
        # ruff: ignore[mutable-class-default]
        widgets = {
            "enforced_checks": SelectChecksWidget,
            "secondary_language": SortedSelect,
            "language_code_style": SortedSelect,
            "license": SearchableSelect,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "enforced_checks": SelectChecksField,
        }

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(request, *args, **kwargs)
        parent_scope: InheritedSettingsScope = (
            "category" if self.instance.category_id else "project"
        )
        self.setup_inherited_settings(parent_scope, has_parent=True)
        self.helper.layout = Layout(
            TabHolder(
                Tab(
                    gettext("Basic"),
                    "name",
                    ContextDiv(
                        template="snippets/settings-organize.html",
                        context={
                            "object": self.instance,
                            "type": "category",
                        },
                    ),
                    Fieldset(
                        gettext("License"),
                        InheritedSetting("license"),
                        InheritedSetting("agreement"),
                    ),
                    css_id="basic",
                ),
                Tab(
                    gettext("Workflow"),
                    "check_flags",
                    InheritedSetting("enforced_checks"),
                    InheritedSetting("secondary_language"),
                    InheritedSetting("new_lang"),
                    InheritedSetting("language_code_style"),
                    css_id="workflow",
                ),
                Tab(
                    gettext("Commit messages"),
                    InheritedSetting("commit_message"),
                    InheritedSetting("add_message"),
                    InheritedSetting("delete_message"),
                    InheritedSetting("merge_message"),
                    InheritedSetting("addon_message"),
                    InheritedSetting("pull_message"),
                    css_id="messages",
                ),
                template="layout/pills.html",
            )
        )

    def clean(self) -> None:
        super().clean()
        self.preserve_inherited_values()


class ProjectSettingsForm(
    InheritedSettingsFormMixin,
    SettingsBaseForm,
    ProjectDocsMixin,
    ProjectAntispamMixin,
):
    """Project settings form."""

    class Meta:
        model = Project
        fields = (
            "name",
            "web",
            "instructions",
            "use_shared_tm",
            "contribute_shared_tm",
            "use_workspace_tm",
            "contribute_workspace_tm",
            "autoclean_tm",
            "enable_hooks",
            "language_aliases",
            "inherit_license",
            "license",
            "inherit_agreement",
            "agreement",
            "inherit_new_lang",
            "new_lang",
            "inherit_language_code_style",
            "language_code_style",
            "inherit_secondary_language",
            "secondary_language",
            "access_control",
            "public_sharing",
            "enforced_2fa",
            "translation_review",
            "source_review",
            "commit_policy",
            "check_flags",
            "enforced_checks",
            "inherit_enforced_checks",
            "inherit_commit_message",
            "commit_message",
            "inherit_add_message",
            "add_message",
            "inherit_delete_message",
            "delete_message",
            "inherit_merge_message",
            "merge_message",
            "inherit_addon_message",
            "addon_message",
            "inherit_pull_message",
            "pull_message",
        )
        # ruff: ignore[mutable-class-default]
        widgets = {
            "access_control": forms.RadioSelect,
            "instructions": MarkdownTextarea,
            "language_aliases": forms.TextInput,
            "enforced_checks": SelectChecksWidget,
            "secondary_language": SortedSelect,
            "language_code_style": SortedSelect,
            "license": SearchableSelect,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "check_flags": FlagField,
            "enforced_checks": SelectChecksField,
        }

    def clean(self) -> None:
        data = self.cleaned_data
        Project.apply_hosted_tm_contribution(data, defaults=self.instance)

        # ACCESS_PUBLIC = 0, so the condition can not be simplified to not data["access_control"]
        if (
            "access_control" not in data
            or data["access_control"] is None
            # ruff: ignore[compare-to-empty-string]
            or data["access_control"] == ""
        ):
            data["access_control"] = self.instance.access_control
        access = data["access_control"]

        self.changed_access = access != self.instance.access_control
        self.changed_public_sharing = (
            data.get("public_sharing", self.instance.public_sharing)
            != self.instance.public_sharing
        )

        if self.changed_access and not self.user_can_change_access:
            raise ValidationError(
                {
                    "access_control": gettext(
                        "You do not have permission to change project access control."
                    )
                }
            )
        if self.changed_public_sharing and not self.user_can_change_access:
            raise ValidationError(
                {
                    "public_sharing": gettext(
                        "You do not have permission to change project access settings."
                    )
                }
            )
        if self.changed_access:
            unlicensed = self.instance.get_unlicensed_components_for_access(
                access,
                license_value=data.get("license", self.instance.license),
                inherit_license=data.get(
                    "inherit_license", self.instance.inherit_license
                ),
                workspace=self.instance.workspace,
            )
            if unlicensed:
                raise ValidationError(
                    {
                        "access_control": format_html(
                            "{} {}",
                            gettext(
                                "You must specify a license for these components to make them publicly accessible:"
                            ),
                            format_html_join_comma(
                                '<a href="{}">{}</a>',
                                (
                                    (component.get_absolute_url(), component.name)
                                    for component in unlicensed
                                ),
                            ),
                        )
                    }
                )

        if (
            data.get("commit_policy") != self.instance.commit_policy
            and data.get("commit_policy") == CommitPolicyChoices.APPROVED_ONLY
            and not data.get("translation_review", self.instance.translation_review)
        ):
            raise ValidationError(
                {
                    "commit_policy": gettext(
                        "Approved-only commit policy requires translation reviews to be enabled. "
                        "Please enable translation reviews first or choose a different commit policy."
                    )
                }
            )

        if (
            data.get("translation_review") != self.instance.translation_review
            and not data.get("translation_review")
            and data.get("commit_policy", self.instance.commit_policy)
            == CommitPolicyChoices.APPROVED_ONLY
        ):
            raise ValidationError(
                {
                    "translation_review": gettext(
                        "Translation reviews are required for approved-only commit policy. "
                        "Please choose a different commit policy before disabling translation reviews."
                    )
                }
            )

        self.preserve_inherited_values()

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(request, *args, **kwargs)
        parent_scope: InheritedSettingsScope = "workspace"
        self.setup_inherited_settings(
            parent_scope, has_parent=self.instance.workspace_id is not None
        )
        self.user = request.user
        self.user_can_change_access = request.user.has_perm(
            "billing:project.permissions", self.instance
        )
        self.changed_access = False
        self.changed_public_sharing = False
        self.helper.form_tag = False
        if not self.user_can_change_access:
            disabled = {"disabled": True}
            self.fields["access_control"].required = False
            self.fields["access_control"].help_text = gettext(
                "You do not have permission to change project access control."
            )
            self.fields["public_sharing"].disabled = True
        else:
            disabled = {}
        self.helper.layout = Layout(
            TabHolder(
                Tab(
                    gettext("Basic"),
                    "name",
                    ContextDiv(
                        template="snippets/settings-organize.html",
                        context={
                            "object": self.instance,
                            "type": "project",
                        },
                    ),
                    "web",
                    "instructions",
                    Fieldset(
                        gettext("License"),
                        InheritedSetting("license"),
                        InheritedSetting("agreement"),
                    ),
                    css_id="basic",
                ),
                Tab(
                    gettext("Access"),
                    InlineRadios(
                        "access_control",
                        template="%s/layout/radioselect_access.html",
                        **disabled,
                    ),
                    "public_sharing",
                    "enforced_2fa",
                    css_id="access",
                ),
                Tab(
                    gettext("Workflow"),
                    "use_shared_tm",
                    "contribute_shared_tm",
                    "use_workspace_tm",
                    "contribute_workspace_tm",
                    "autoclean_tm",
                    "check_flags",
                    InheritedSetting("enforced_checks"),
                    "enable_hooks",
                    "language_aliases",
                    InheritedSetting("secondary_language"),
                    InheritedSetting("new_lang"),
                    InheritedSetting("language_code_style"),
                    "translation_review",
                    "source_review",
                    "commit_policy",
                    ContextDiv(
                        template="snippets/project-workflow-settings.html",
                        context={
                            "object": self.instance,
                            "project_languages": sort_unicode(
                                self.instance.project_languages.preload(),
                                lambda item: str(item.language),
                            ),
                            "custom_workflows": set(
                                self.instance.workflowsetting_set.values_list(
                                    "language_id", flat=True
                                )
                            ),
                        },
                    ),
                    css_id="workflow",
                ),
                Tab(
                    gettext("Commit messages"),
                    InheritedSetting("commit_message"),
                    InheritedSetting("add_message"),
                    InheritedSetting("delete_message"),
                    InheritedSetting("merge_message"),
                    InheritedSetting("addon_message"),
                    InheritedSetting("pull_message"),
                    css_id="messages",
                ),
                Tab(
                    gettext("Components"),
                    ContextDiv(
                        template="snippets/project-component-settings.html",
                        context={"object": self.instance, "user": request.user},
                    ),
                    css_id="components",
                ),
                template="layout/pills.html",
            )
        )

        if settings.OFFER_HOSTING:
            self.fields["contribute_shared_tm"].widget = forms.HiddenInput()
            self.fields["use_shared_tm"].help_text = gettext(
                "Uses and contributes to the pool of shared translations "
                "between projects. Enabling this publishes source strings, "
                "translations, and project and component origin regardless of "
                "project access control."
            )
            self.fields["contribute_workspace_tm"].widget = forms.HiddenInput()
            self.fields["use_workspace_tm"].help_text = gettext(
                "Uses and contributes to the pool of shared translations "
                "between projects in the workspace."
            )
            self.fields["access_control"].choices = [
                choice
                for choice in self.fields["access_control"].choices
                if choice[0] != Project.ACCESS_CUSTOM
            ]


class ProjectRenameForm(SettingsBaseForm, ProjectDocsMixin):
    """Project renaming form."""

    class Meta:
        model = Project
        # ruff: ignore[mutable-class-default]
        fields = ["name", "slug"]


class ProjectMoveForm(forms.Form):
    """Project workspace move form."""

    workspace = forms.Field(label=gettext_lazy("Workspace"))

    def __init__(
        self, request: AuthenticatedHttpRequest, *args, instance: Project, **kwargs
    ) -> None:
        self.request = request
        self.instance = instance
        self.allow_standalone = instance.workspace_id is not None and (
            request.user.has_perm("project.add")
        )
        self.target_workspaces = get_project_move_target_workspaces(
            request.user, instance
        )
        self.use_uuid_input = (
            self.target_workspaces.count() > PROJECT_MOVE_WORKSPACE_SELECT_LIMIT
        )
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False

        if self.use_uuid_input:
            help_text = gettext(
                "Enter the UUID of a workspace where you have permission to edit "
                "settings and add projects."
            )
            if self.allow_standalone:
                help_text = gettext(
                    "Enter the UUID of a workspace where you have permission to edit "
                    "settings and add projects, or leave empty to move the project "
                    "out of a workspace."
                )
            self.fields["workspace"] = forms.UUIDField(
                label=gettext_lazy("Workspace"),
                required=not self.allow_standalone,
                help_text=help_text,
            )
        else:
            self.fields["workspace"] = WorkspaceChoiceField(
                label=gettext_lazy("Workspace"),
                queryset=(
                    self.target_workspaces.with_display_names().order_by_display_name()
                ),
                required=not self.allow_standalone,
                empty_label=gettext("No workspace") if self.allow_standalone else None,
            )

    def clean_workspace(self):
        workspace = self.cleaned_data["workspace"]
        if self.use_uuid_input and workspace is not None:
            try:
                workspace = Workspace.objects.get(pk=workspace)
            except Workspace.DoesNotExist as exc:
                raise ValidationError(gettext("No matching workspace found.")) from exc

        if validation_error := get_project_workspace_move_error(
            self.request.user, self.instance, workspace, reject_unchanged=True
        ):
            raise ValidationError(validation_error)
        candidate = copy.copy(self.instance)
        candidate.workspace = workspace
        candidate.validate_machinery_workspace_change()
        return workspace

    def save(self) -> Project:
        self.instance.workspace = self.cleaned_data["workspace"]
        self.instance.save(update_fields=["workspace"])
        return self.instance


class WorkspaceMixin(forms.Form):
    # This is fake field with is either hidden or configured
    # in the view
    workspace = WorkspaceChoiceField(
        label=gettext_lazy("Workspace"),
        queryset=Workspace.objects.none(),
        required=False,
        empty_label=None,
    )


class ProjectCreateForm(
    WorkspaceMixin, SettingsBaseForm, ProjectDocsMixin, ProjectAntispamMixin
):
    """Project creation form."""

    class Meta:
        model = Project
        fields = ("name", "slug", "web", "instructions", "license", "workspace")
        # ruff: ignore[mutable-class-default]
        widgets = {
            "license": SearchableSelect,
        }


class ProjectImportCreateForm(ProjectCreateForm):
    skip_duplicates = forms.BooleanField(
        label=gettext_lazy("Skip duplicate target translations"),
        help_text=gettext_lazy(
            "The repository files are preserved. Weblate data listed for the skipped translations will be omitted."
        ),
        required=True,
    )
    duplicate_scope = forms.CharField(widget=forms.HiddenInput)

    class Meta:
        model = Project
        fields = ("name", "slug", "workspace")

    def __init__(
        self,
        request: AuthenticatedHttpRequest,
        projectbackup: ProjectBackup,
        *args,
        **kwargs,
    ) -> None:
        kwargs["initial"] = {
            "name": projectbackup.data["project"]["name"],
            "slug": projectbackup.data["project"]["slug"],
        }
        super().__init__(request, *args, **kwargs)
        self.projectbackup = projectbackup
        collision_fields = []
        if projectbackup.skipped_translations:
            self.initial["duplicate_scope"] = projectbackup.duplicate_scope
            collision_fields.extend(
                [Field("skip_duplicates"), Field("duplicate_scope")]
            )
        else:
            del self.fields["skip_duplicates"], self.fields["duplicate_scope"]
        has_billing = "weblate.billing" in settings.INSTALLED_APPS
        self.helper.layout = Layout(
            ContextDiv(
                template="trans/project_import_info.html",
                context={
                    "projectbackup": projectbackup,
                    "non_public_project": (
                        has_billing
                        and projectbackup.data["project"]["access_control"]
                        != Project.ACCESS_PUBLIC
                    ),
                    "restricted_components": (
                        projectbackup.get_restricted_components() if has_billing else []
                    ),
                },
            ),
            *collision_fields,
            Field("name"),
            Field("slug"),
            Field("workspace"),
        )

    def clean_duplicate_scope(self) -> str:
        scope = self.cleaned_data["duplicate_scope"]
        if scope != self.projectbackup.duplicate_scope:
            raise ValidationError(
                gettext(
                    "The conflicting translations changed. Reload this page to review the updated preview."
                )
            )
        return scope


class ProjectImportForm(WorkspaceMixin, forms.Form):
    """Component base form."""

    zipfile = forms.FileField(
        label=gettext_lazy("ZIP file containing project backup"),
        validators=[
            validate_project_backup_upload_size,
            FileExtensionValidator(allowed_extensions=["zip"]),
        ],
        widget=forms.FileInput(attrs={"accept": ".zip,application/zip"}),
    )

    def __init__(
        self, request: AuthenticatedHttpRequest, projectbackup=None, *args, **kwargs
    ) -> None:
        kwargs.pop("instance", None)
        super().__init__(*args, **kwargs)
        self.request = request
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Field("zipfile"),
            Field("workspace"),
        )

    def clean_zipfile(self):
        zipfile = self.cleaned_data["zipfile"]
        backup = ProjectBackup(fileio=zipfile)
        try:
            backup.validate(preview=True)
        except jsonschema.exceptions.ValidationError as error:
            version = backup.data.get("metadata", {}).get("version", "unknown")
            error_message = gettext(
                "The backup is from an incompatible version (%(version)s). Please upgrade your Weblate instance."
            ) % {"version": version}
            raise ValidationError(
                gettext("Could not load project backup: %s") % error_message
            ) from error
        except Exception as error:
            raise ValidationError(
                [gettext("Could not load project backup."), *format_backup_error(error)]
            ) from error
        self.cleaned_data["projectbackup"] = backup
        return zipfile


class MatrixLanguageForm(forms.Form):
    """Form for requesting a new language."""

    lang = forms.MultipleChoiceField(
        label=gettext_lazy("Languages"), choices=[], widget=forms.SelectMultiple
    )

    def __init__(self, component, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        languages = Language.objects.filter(translation__component=component).exclude(
            pk=component.source_language_id
        )
        self.fields["lang"].choices = languages.as_choices()

    def clean_lang(self) -> list[str]:
        # A language contributes exactly one matrix column, in request order.
        return list(dict.fromkeys(self.cleaned_data["lang"]))


class NewUnitBaseForm(forms.Form):
    variant = forms.ModelChoiceField(
        Unit.objects.none(),
        widget=forms.HiddenInput,
        required=False,
    )

    def __init__(
        self,
        translation: Translation,
        user: User,
        data: dict | None = None,
        initial: dict | None = None,
        is_source_plural: Literal[True] | None = None,
        auto_id: str = "id_%s",
    ) -> None:
        super().__init__(data=data, initial=initial, auto_id=auto_id)
        self.translation = translation
        self.user = user
        self.is_source_plural = is_source_plural
        self.patch_fields()

    def patch_fields(self) -> None:
        self.fields["variant"].queryset = self.translation.unit_set.all()
        if self.translation.component.is_glossary:
            self.patch_glossary_fields()

    def patch_glossary_fields(self) -> None:
        self.fields.pop("auto_context", None)
        self.fields.setdefault(
            "explanation",
            forms.CharField(label=gettext_lazy("Explanation"), required=False),
        )
        self.fields["glossary_meaning"] = forms.BooleanField(
            widget=forms.HiddenInput, required=False
        )
        self.fields["existing_glossary_source"] = forms.IntegerField(
            widget=forms.HiddenInput, required=False
        )

    def save_kwargs(self) -> NewUnitSaveParams:
        result: NewUnitSaveParams = {**self.as_kwargs()}
        if "glossary_meaning" in self.fields:
            result["glossary_meaning"] = self.cleaned_data["glossary_meaning"]
            result["existing_glossary_source"] = self.cleaned_data[
                "existing_glossary_source"
            ]
        return result

    def clean(self) -> None:
        try:
            data = self.as_kwargs()
        except KeyError:
            # Probably the validation of some fields has failed
            return
        self.translation.validate_new_unit_data(**data)

    def get_glossary_flags(self) -> str:
        return ""

    def as_kwargs(self) -> NewUnitParams:
        context = self.cleaned_data.get("context", "")
        if existing_source := self.cleaned_data.get("existing_glossary_source"):
            try:
                context = self.translation.component.source_translation.unit_set.get(
                    pk=existing_source
                ).context
            except Unit.DoesNotExist as error:
                raise ValidationError(
                    gettext("Select an existing term in this glossary.")
                ) from error
        flags = Flags()
        flags.merge(self.get_glossary_flags())
        variant = self.cleaned_data.get("variant")
        if variant:
            flags.set_value("variant", variant.source)
        return {
            "context": context,
            "source": self.cleaned_data["source"],
            "target": self.cleaned_data.get("target"),
            "extra_flags": flags.format_for_storage(),
            "explanation": self.cleaned_data.get("explanation", ""),
            "auto_context": self.cleaned_data.get("auto_context", False),
        }


class SourceEditForm(UnitForm):
    content_hash = forms.IntegerField(widget=forms.HiddenInput)
    source = PluralField(label=gettext_lazy("Source string"), required=True)
    context = forms.CharField(label=gettext_lazy("Key or context"), required=False)
    explanation = forms.CharField(
        label=gettext_lazy("Source explanation"), required=False, widget=forms.Textarea
    )

    def __init__(self, unit, user, data=None) -> None:
        from weblate.formats.source_edit import editable_fields  # ruff: ignore[import-outside-top-level]

        source_unit = unit.source_unit
        super().__init__(
            source_unit,
            data=data,
            auto_id="id_source_edit_%s",
            initial={
                "source": source_unit,
                "context": source_unit.context,
                "explanation": source_unit.explanation,
                "content_hash": source_unit.content_hash,
            },
        )
        self.fields["source"].widget.profile = user.profile
        self.fields["source"].widget.unit = source_unit
        self.fields["source"].widget.edit_source = True
        component = source_unit.translation.component
        fields = editable_fields(
            component.file_format,
            monolingual=component.has_template(),
            file_format_params=component.file_format_params,
        )
        for field in ("source", "context"):
            if field not in fields:
                del self.fields[field]
        if not user.has_perm("source.edit", source_unit.translation):
            del self.fields["explanation"]


class NewMonolingualUnitForm(NewUnitBaseForm):
    context = forms.CharField(
        label=gettext_lazy("Translation key"),
        help_text=gettext_lazy(
            "Key used to identify the string in the translation file. "
            "File-format specific rules might apply."
        ),
        required=True,
    )
    source = PluralField(
        label=gettext_lazy("Source language text"),
        help_text=gettext_lazy(
            "You can edit this later, as with any other string in the source language."
        ),
        required=True,
    )

    def patch_fields(self) -> None:
        super().patch_fields()
        self.fields["source"].widget.profile = self.user.profile
        self.fields["source"].widget.is_source_plural = self.is_source_plural
        self.fields["source"].initial = self.fields["source"].widget.unit = Unit(
            translation=self.translation, id_hash=0
        )


class NewBilingualSourceUnitForm(NewUnitBaseForm):
    context = forms.CharField(
        label=gettext_lazy("Context"),
        help_text=gettext_lazy("Optional context to clarify the source strings."),
        required=False,
    )
    auto_context = forms.BooleanField(
        required=False,
        initial=True,
        label=gettext_lazy(
            "Auto-adjust context when an identical string already exists."
        ),
    )
    source = PluralField(
        label=gettext_lazy("Source string"),
        required=True,
    )

    def patch_fields(self) -> None:
        super().patch_fields()
        self.fields["context"].label = self.translation.component.context_label
        self.fields["source"].widget.profile = self.user.profile
        self.fields["source"].widget.is_source_plural = self.is_source_plural
        self.fields["source"].initial = self.fields["source"].widget.unit = Unit(
            translation=self.translation.component.source_translation, id_hash=0
        )


class NewBilingualUnitForm(NewBilingualSourceUnitForm):
    target = PluralField(
        label=gettext_lazy("Translated string"),
        help_text=gettext_lazy(
            "You can edit this later, as with any other string in the translation."
        ),
        required=True,
    )

    def patch_fields(self) -> None:
        super().patch_fields()
        self.fields["target"].widget.profile = self.user.profile
        self.fields["target"].widget.is_source_plural = self.is_source_plural
        self.fields["target"].initial = self.fields["target"].widget.unit = Unit(
            translation=self.translation, id_hash=0
        )


class GlossaryAddMixin(NewUnitBaseForm):
    terminology = forms.BooleanField(
        label=gettext_lazy("Terminology"),
        help_text=gettext_lazy("String will be part of the glossary in all languages"),
        required=False,
    )
    forbidden = forms.BooleanField(
        label=gettext_lazy("Forbidden translation"),
        help_text=gettext_lazy(
            "Mark this option for translations that should not be used."
        ),
        required=False,
    )
    read_only = forms.BooleanField(
        label=gettext_lazy("Untranslatable term"),
        help_text=gettext_lazy(
            "Mark this option if the sentence should stay as in the source language, without change."
        ),
        required=False,
    )

    def can_edit_terminology(self) -> bool:
        return bool(self.user.has_perm("glossary.terminology", self.translation))

    def patch_fields(self) -> None:
        super().patch_fields()
        if not self.can_edit_terminology():
            self.fields["terminology"].widget = forms.HiddenInput()

    def get_glossary_flags(self) -> str:
        result = []
        if self.cleaned_data.get("terminology"):
            result.append("terminology")
        if self.cleaned_data.get("forbidden"):
            result.append("forbidden")
        if self.cleaned_data.get("read_only"):
            result.append("read-only")
        return ", ".join(result)

    def clean(self) -> None:
        if not self.can_edit_terminology() and self.cleaned_data.get("terminology"):
            raise ValidationError(
                gettext("You do not have permission to create terminology.")
            )
        if self.cleaned_data.get("forbidden") and self.cleaned_data.get("read_only"):
            raise ValidationError(
                gettext(
                    "A glossary entry cannot be both untranslatable and forbidden in the same language."
                )
            )
        super().clean()


class NewBilingualGlossarySourceUnitForm(GlossaryAddMixin, NewBilingualSourceUnitForm):
    def patch_fields(self) -> None:
        super().patch_fields()
        self.fields["terminology"].initial = self.can_edit_terminology()


class NewBilingualGlossaryUnitForm(GlossaryAddMixin, NewBilingualUnitForm):
    pass


def get_new_unit_form(
    translation: Translation,
    user: User,
    data: dict | None = None,
    initial: dict | None = None,
    is_source_plural: Literal[True] | None = None,
):
    if translation.component.has_template():
        return NewMonolingualUnitForm(
            translation,
            user,
            data=data,
            initial=initial,
            is_source_plural=is_source_plural,
        )
    if translation.component.is_glossary:
        if translation.is_source:
            return NewBilingualGlossarySourceUnitForm(
                translation,
                user,
                data=data,
                initial=initial,
                is_source_plural=is_source_plural,
            )
        return NewBilingualGlossaryUnitForm(
            translation,
            user,
            data=data,
            initial=initial,
            is_source_plural=is_source_plural,
        )
    if translation.is_source:
        return NewBilingualSourceUnitForm(
            translation,
            user,
            data=data,
            initial=initial,
            is_source_plural=is_source_plural,
        )
    return NewBilingualUnitForm(
        translation,
        user,
        data=data,
        initial=initial,
        is_source_plural=is_source_plural,
    )


class UnitSelectionField(forms.Field):
    """List of string IDs as posted by the selection checkboxes."""

    widget = forms.MultipleHiddenInput

    def to_python(self, value) -> list[int]:
        if not value:
            return []
        if isinstance(value, str):
            value = [value]
        items = [
            stripped
            for item in value
            for part in str(item).split(",")
            if (stripped := part.strip())
        ]
        try:
            return sorted({int(item) for item in items})
        except (TypeError, ValueError) as error:
            raise ValidationError(
                gettext("Invalid string selection!"), code="invalid"
            ) from error


class BulkEditForm(forms.Form):
    q = QueryField(required=True)
    search_type = forms.ChoiceField(
        label=gettext_lazy("Search type"),
        choices=[
            ("text", gettext_lazy("Text")),
            ("regex", gettext_lazy("Regular expression")),
        ],
        widget=forms.RadioSelect,
        initial="text",
        required=False,
    )
    search = forms.CharField(
        label=gettext_lazy("Search string"),
        required=False,
        strip=False,
        help_text=gettext_lazy(
            "Case-sensitive text or regular expression to replace in matching strings. Leave empty to disable replacement."
        ),
    )
    replacement = forms.CharField(
        label=gettext_lazy("Replacement string"),
        required=False,
        strip=False,
        help_text=gettext_lazy(
            r"Leave empty to remove matching text. In regular expression mode, use \1 for the first captured group. Named group references are also supported."
        ),
    )
    state = forms.ChoiceField(
        label=gettext_lazy("State to set"),
        choices=[(-1, gettext_lazy("Do not change"))],
    )
    path = forms.CharField(widget=forms.HiddenInput, required=False)
    add_flags = FlagField(label=gettext_lazy("Add flags"), required=False)
    remove_flags = FlagField(label=gettext_lazy("Remove flags"), required=False)
    add_translation_flags = FlagField(label=gettext_lazy("Add flags"), required=False)
    remove_translation_flags = FlagField(
        label=gettext_lazy("Remove flags"),
        required=False,
        help_text=gettext_lazy(
            "Only flags set directly on these translations are removed. "
            "Inherited flags remain in effect."
        ),
    )
    add_labels = CachedModelMultipleChoiceField(
        queryset=Label.objects.none(),
        label=gettext_lazy("Add labels"),
        widget=forms.CheckboxSelectMultiple(),
        required=False,
    )
    remove_labels = CachedModelMultipleChoiceField(
        queryset=Label.objects.none(),
        label=gettext_lazy("Remove labels"),
        widget=forms.CheckboxSelectMultiple(),
        required=False,
    )

    def __init__(
        self,
        user: User | None,
        obj: Project
        | Translation
        | Component
        | ProjectLanguage
        | Category
        | CategoryLanguage
        | Workspace
        | None,
        *args,
        **kwargs,
    ) -> None:
        project = kwargs.pop("project", None)
        labels = kwargs.pop("labels", None)
        selection = kwargs.pop("selection", False)
        kwargs["auto_id"] = "id_bulk_%s"
        if obj is not None:
            kwargs["initial"] = {
                "path": getattr(obj, "full_slug", "/".join(obj.get_url_path()))
            }
        super().__init__(*args, **kwargs)
        if selection:
            self.fields["q"].required = False
            self.fields["units"] = UnitSelectionField(required=False)
        if labels is None:
            # Labels are project-scoped, so non-project bulk edit scopes do not
            # offer label operations to avoid applying labels across projects.
            labels = (
                Label.objects.none() if project is None else project.label_set.order()
            )
        if labels:
            self.fields["remove_labels"].queryset = labels
            self.fields["add_labels"].queryset = labels

        excluded = {STATE_READONLY}
        show_review = True
        if user is not None and not user.has_perm("unit.review", obj):
            show_review = False
            excluded.add(STATE_APPROVED)

        # Filter offered states
        choices = self.fields["state"].choices

        # Special case for list_addons
        if isinstance(obj, Component) and obj.pk == -1:
            show_review = False
        choices.extend(
            (state, get_state_label(state, label, show_review))
            for state, label in StringState.choices
            if state not in excluded
        )
        self.fields["state"].choices = choices

        self.helper = FormHelper(self)
        self.helper.form_tag = False
        if selection:
            self.helper.layout = Layout(
                Div(template="snippets/bulk-selection-help.html"),
                Field("state"),
            )
        else:
            self.helper.layout = Layout(
                Div(template="snippets/bulk-help.html"),
                SearchField("q", user=user, project=get_saved_search_project(obj)),
                Field("path"),
                Field("state"),
            )

        self.helper.layout.extend(
            [Field("search_type"), Field("search"), Field("replacement")]
        )
        if user is not None:
            self.fields["preview"] = forms.BooleanField(
                label=gettext_lazy("Preview changes"),
                required=False,
                initial=True,
            )
            self.helper.layout.append(Field("preview"))
        for group in self.get_field_groups(selection=selection):
            add_field, remove_field = group.fields
            if add_field == "add_labels":
                if not labels:
                    continue
                fields = [InlineCheckboxes(add_field), InlineCheckboxes(remove_field)]
            else:
                fields = [Field(add_field), Field(remove_field)]
                self.fields[add_field].widget.attrs["placeholder"] = gettext(
                    "Choose flags to add…"
                )
                self.fields[remove_field].widget.attrs["placeholder"] = gettext(
                    "Choose flags to remove…"
                )
            self.helper.layout.append(
                group.as_fieldset(
                    self,
                    Div(
                        *(Div(field, css_class="col-md-6") for field in fields),
                        css_class="row",
                    ),
                )
            )

    def get_field_groups(self, *, selection: bool = False) -> list[FormFieldGroup]:
        """Describe all operations, including labels without available UI choices."""
        return [
            FormFieldGroup(
                gettext("Source flags"),
                ("add_flags", "remove_flags"),
                gettext(
                    "Flags are set on the source strings corresponding to your "
                    "selection and apply to their translations in every language."
                )
                if selection
                else gettext(
                    "Flags are set on the source strings corresponding to your filter "
                    "results and apply to their translations in every language."
                ),
            ),
            FormFieldGroup(
                gettext("Translation flags"),
                ("add_translation_flags", "remove_translation_flags"),
                gettext(
                    "Flags apply only to translations in your selection. "
                    "Source strings are excluded."
                )
                if selection
                else gettext(
                    "Flags apply only to translations matching your filter. "
                    "Source strings are excluded."
                ),
            ),
            FormFieldGroup(
                gettext("Labels"),
                ("add_labels", "remove_labels"),
                gettext(
                    "Labels apply to the source strings corresponding to your "
                    "selection and are shared across all languages."
                )
                if selection
                else gettext(
                    "Labels apply to the source strings corresponding to your filter "
                    "results and are shared across all languages."
                ),
            ),
        ]

    def clean(self):
        cleaned_data = super().clean() or {}
        cleaned_data["search_type"] = cleaned_data.get("search_type") or "text"
        BulkReplacement(
            cleaned_data.get("search", ""),
            cleaned_data.get("replacement", ""),
            cleaned_data["search_type"],
        )
        if cleaned_data.get("search") and cleaned_data.get("state") == str(STATE_EMPTY):
            raise ValidationError(
                gettext("Choose either replacement or clearing translations.")
            )
        if (
            "units" in self.fields
            and not cleaned_data.get("q")
            and not cleaned_data.get("units")
        ):
            raise ValidationError(
                gettext("Select strings to edit or enter a search query.")
            )
        return cleaned_data

    def get_query(self) -> str:
        """Return search query matching the strings to be edited."""
        if units := self.cleaned_data.get("units"):
            selection = ",".join(str(unit) for unit in units)
            return f"id:{selection}"
        return self.cleaned_data["q"]


class ContributorAgreementForm(forms.Form):
    confirm = forms.BooleanField(
        label=gettext_lazy("I accept the contributor license agreement"), required=True
    )
    next = forms.CharField(required=False, widget=forms.HiddenInput)


class BaseDeleteForm(forms.Form):
    confirm = forms.CharField(required=True)
    warning_template = ""

    def __init__(self, obj, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.obj = obj
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            ContextDiv(
                template=self.warning_template,
                css_class="form-group",
                context=self.get_template_context(obj),
            ),
            Field("confirm"),
        )
        self.helper.form_tag = False

    def get_template_context(self, obj):
        return {"object": obj}

    def clean(self) -> None:
        if self.cleaned_data.get("confirm") != self.obj.full_slug:
            raise ValidationError(
                gettext("The slug does not match the one marked for deletion!")
            )


class TranslationDeleteForm(BaseDeleteForm):
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy(
            "Please type in the full slug of the translation to confirm."
        ),
        required=True,
    )
    warning_template = "trans/delete-translation.html"

    def get_template_context(self, obj):
        context = super().get_template_context(obj)
        context["languages_addon"] = any(
            addon.name == "weblate.consistency.languages"
            for addon in obj.component.addons_cache.addons
        )
        return context


class ComponentDeleteForm(BaseDeleteForm):
    delete_memory = forms.BooleanField(
        label=gettext_lazy("Delete translation memory created from this component"),
        help_text=gettext_lazy(
            "Select this to delete project, workspace, and shared translation memory entries created from this component. Leave it unselected to retain them. Personal and uploaded entries are always preserved."
        ),
        required=False,
    )
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy(
            "Please type in the full slug of the component to confirm."
        ),
        required=True,
    )
    warning_template = "trans/delete-component.html"

    def __init__(self, obj, *args, **kwargs) -> None:
        super().__init__(obj, *args, **kwargs)
        self.helper.layout.insert(1, Field("delete_memory"))


class ProjectDeleteForm(BaseDeleteForm):
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy("Please type in the slug of the project to confirm."),
        required=True,
    )
    warning_template = "trans/delete-project.html"

    def get_template_context(self, obj):
        context = super().get_template_context(obj)
        components = obj.component_set.order()
        context["components"] = components
        context["components_count"] = components.count()
        return context


class CategoryDeleteForm(BaseDeleteForm):
    delete_memory = forms.BooleanField(
        label=gettext_lazy(
            "Delete translation memory created from components in this category"
        ),
        help_text=gettext_lazy(
            "Select this to delete project, workspace, and shared translation memory entries created from components in this category. Leave it unselected to retain them. Personal and uploaded entries are always preserved."
        ),
        required=False,
    )
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy("Please type in the slug of the category to confirm."),
        required=True,
    )
    warning_template = "trans/delete-category.html"

    def __init__(self, obj, *args, **kwargs) -> None:
        super().__init__(obj, *args, **kwargs)
        self.helper.layout.insert(1, Field("delete_memory"))


class ProjectLanguageDeleteForm(BaseDeleteForm):
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy(
            "Please type in the slug of the project and language to confirm."
        ),
        required=True,
    )
    warning_template = "trans/delete-project-language.html"

    def get_template_context(self, obj):
        context = super().get_template_context(obj)
        # Components shared into the scope are not removed with the language
        context["translations"] = obj.action_translation_set.prefetch().order()
        return context


class CategoryLanguageDeleteForm(BaseDeleteForm):
    confirm = forms.CharField(
        label=gettext_lazy("Removal confirmation"),
        help_text=gettext_lazy(
            "Please type in the slug of the category and language to confirm."
        ),
        required=True,
    )
    warning_template = "trans/delete-category-language.html"

    def get_template_context(self, obj):
        context = super().get_template_context(obj)
        # Components shared into the scope are not removed with the language
        context["translations"] = obj.action_translation_set.prefetch().order()
        return context


class AnnouncementForm(forms.ModelForm):
    """Announcement posting form."""

    class Meta:
        model = Announcement
        # ruff: ignore[mutable-class-default]
        fields = ["message", "severity", "expiry", "notify"]
        # ruff: ignore[mutable-class-default]
        widgets = {
            "expiry": WeblateDateInput(),
            "message": MarkdownTextarea,
        }


class ChangesDateForm(forms.Form):
    date = forms.DateField(
        label=gettext_lazy("Jump to date"),
        required=False,
        widget=WeblateDateInput(
            attrs={"class": "form-control page-link w-auto rounded-0"}
        ),
        input_formats=["%Y-%m-%d"],
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.today = timezone.localdate()
        self.fields["date"].widget.attrs["max"] = self.today.isoformat()

    def clean_date(self) -> datetime | None:
        value = self.cleaned_data["date"]
        if value is None:
            return None
        if value > self.today:
            raise ValidationError(gettext("The date cannot be in the future."))
        try:
            return from_current_timezone(
                datetime.combine(value + timedelta(days=1), datetime.min.time())
            )
        except (OverflowError, ValueError) as error:
            raise ValidationError(gettext("Invalid date!")) from error


class ChangesForm(forms.Form):
    action = forms.MultipleChoiceField(
        label=gettext_lazy("Action"),
        required=False,
        widget=SortedSelectMultiple,
        choices=ActionEvents.choices,
    )
    user = UserField(
        label=gettext_lazy("Author username"),
        required=False,
        allow_email=False,
        username_first=True,
        help_text=None,
        widget=forms.TextInput(attrs={"data-contributor-autocomplete": "1"}),
    )
    exclude_user = UserField(
        label=gettext_lazy("Exclude author (username)"),
        required=False,
        allow_email=False,
        username_first=True,
        help_text=None,
        widget=forms.TextInput(attrs={"data-contributor-autocomplete": "1"}),
    )
    period = DateRangeField(
        label=gettext_lazy("Date range"),
        required=False,
    )

    def __init__(
        self,
        user: User,
        get_author_changes: Callable[[], QuerySet[Change]],
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.viewer = user
        self.get_author_changes = get_author_changes

    def clean_known_user(self, field: str) -> User | None:
        user = self.cleaned_data[field]
        if (
            user is not None
            and not can_view_profile(self.viewer, user)
            # Names of authors shown in the history are not hidden
            and not self.get_author_changes().filter(user=user).exists()
        ):
            raise ValidationError(gettext("Could not find any such user."))
        return user

    def clean_user(self) -> User | None:
        return self.clean_known_user("user")

    def clean_exclude_user(self) -> User | None:
        return self.clean_known_user("exclude_user")

    def items(self):
        items = []
        for param in sorted(self.cleaned_data):
            value = self.cleaned_data[param]
            # We don't care about empty values
            if not value:
                continue
            if (
                isinstance(value, dict)
                and "start_date" in value
                and "end_date" in value
            ):
                # Convert date to string
                start_date = value["start_date"].strftime("%m/%d/%Y")
                end_date = value["end_date"].strftime("%m/%d/%Y")
                items.append((param, f"{start_date} - {end_date}"))
            elif isinstance(value, User):
                items.append((param, value.username))
            elif isinstance(value, list):
                items.extend((param, part) for part in value)
            else:
                # It should be a string here
                items.append((param, value))
        return items

    def urlencode(self):
        return urlencode(self.items())


class LabelForm(forms.ModelForm):
    class Meta:
        model = Label
        fields = ("name", "description", "color", "project")
        # ruff: ignore[mutable-class-default]
        widgets = {
            "color": ColorWidget(),
            "project": forms.HiddenInput(),
        }

    def clean_project(self):
        # Ignore any passed value, override by current one
        return self.project

    def __init__(self, project: Project, *args, **kwargs) -> None:
        kwargs["initial"] = {"project": project}
        super().__init__(*args, **kwargs)
        self.project = project
        self.helper = FormHelper(self)
        self.helper.form_tag = False


class SavedSearchForm(forms.ModelForm):
    SCOPE_USER = "user"
    SCOPE_PROJECT = "project"

    query = QueryField(required=True, label=gettext_lazy("Search query"))

    class Meta:
        model = SavedSearch
        fields = ("name", "query", "description")

    def __init__(
        self,
        *args,
        user: User,
        project: Project | None = None,
        scope_choice: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.user = user
        self.project = project
        if scope_choice and project is not None:
            self.fields["scope"] = forms.ChoiceField(
                label=gettext_lazy("Available to"),
                choices=(
                    (self.SCOPE_USER, gettext_lazy("Only me")),
                    (
                        self.SCOPE_PROJECT,
                        format_lazy(
                            gettext_lazy("Everybody in project {}"), project.name
                        ),
                    ),
                ),
                initial=self.SCOPE_USER,
                widget=forms.RadioSelect,
            )
        elif self.instance.pk is None:
            self.set_scope(project is not None)
        self.helper = FormHelper(self)
        self.helper.form_tag = False

    def set_scope(self, use_project: bool) -> None:
        if use_project:
            self.instance.project = self.project
            self.instance.user = None
        else:
            self.instance.project = None
            self.instance.user = self.user

    def clean(self):
        super().clean()
        cleaned_data = self.cleaned_data
        if "scope" in self.fields:
            self.set_scope(cleaned_data.get("scope") == self.SCOPE_PROJECT)
        name = cleaned_data.get("name")
        if name:
            if self.instance.project_id is not None:
                existing = SavedSearch.objects.filter(
                    project_id=self.instance.project_id, user__isnull=True
                )
            else:
                existing = SavedSearch.objects.filter(
                    user_id=self.instance.user_id, project__isnull=True
                )
            if existing.filter(name=name).exclude(pk=self.instance.pk).exists():
                self.add_error(
                    "name", gettext("A saved search with this name already exists.")
                )
            elif self.instance.pk is None and existing.count() >= MAX_SAVED_SEARCHES:
                self.add_error(
                    "name",
                    gettext("You can save at most %d searches in each scope.")
                    % MAX_SAVED_SEARCHES,
                )
        return cleaned_data


class ProjectTokenCreateForm(BaseTokenCreateForm):
    bot_kind = PROJECT_BOT

    def __init__(self, project, *args, **kwargs) -> None:
        self.project = project
        super().__init__(*args, **kwargs)

    def save(self, *args, acting_user: User | None = None, **kwargs):
        result = super().save(*args, **kwargs)
        self.project.add_user(self.instance, "Administration", allow_bot=True)
        AuditLog.objects.create(
            self.instance,
            None,
            "token-created",
            project=self.project.name,
            username=acting_user.username if acting_user is not None else None,
        )
        return result

    def get_bot_basename(self) -> str:
        return (
            f"{PROJECT_BOT_USERNAME_PREFIX}{self.project.slug}-"
            f"{slugify(self.instance.full_name)}"
        )


class ProjectGroupDeleteForm(forms.Form):
    group = forms.ModelChoiceField(
        Group.objects.none(),
        widget=forms.HiddenInput,
        required=True,
    )

    def __init__(self, project, *args, **kwargs) -> None:
        self.project = project
        super().__init__(*args, **kwargs)
        self.fields["group"].queryset = project.defined_groups.all()


class ProjectUserGroupForm(ProjectMemberManageForm):
    groups = forms.ModelMultipleChoiceField(
        Group.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        label=gettext_lazy("Teams"),
        required=False,
    )

    def __init__(
        self,
        project,
        *args,
        group_queryset: QuerySet[Group] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(project, *args, **kwargs)
        self.fields["user"].widget = forms.HiddenInput()
        groups_queryset = (
            group_queryset
            if group_queryset is not None
            else project.defined_groups.all()
        )
        groups = list(groups_queryset)
        self.fields["groups"].queryset = groups_queryset
        selected_group_ids = self.get_selected_group_ids()
        user_value = (
            self.data.get(self.add_prefix("user"))
            if self.is_bound
            else self.initial.get("user")
        )
        try:
            selected_user = cast("UserField", self.fields["user"]).clean(user_value)
        except ValidationError:
            selected_user = None
        for group in groups:
            limit_language_queryset = get_limit_languages_queryset(
                project, group.pk, selected_user.pk if selected_user else None
            )
            self.fields[self.get_limit_languages_field(group)] = LimitLanguagesField(
                limit_language_queryset,
                help_text=None,
                hide_placeholder=True,
                language_choices=get_language_code_choices(limit_language_queryset),
            )
            limit_field = self.fields[self.get_limit_languages_field(group)]
            limit_field.disabled = str(group.pk) not in selected_group_ids
            limit_field.widget.attrs["aria-label"] = gettext(
                "Limit languages for %(team)s"
            ) % {"team": group}
        self.membership_fields = [
            {
                "group": group,
                "value": str(group.pk),
                "checkbox_id": f"{self['groups'].id_for_label}_{index}",
                "checked": str(group.pk) in selected_group_ids,
                "limit_field": self[self.get_limit_languages_field(group)],
            }
            for index, group in enumerate(groups)
        ]

    def clean_user(self) -> User:
        user = self.cleaned_data["user"]
        if not user.groups.filter(defining_project=self.project).exists():
            validate_team_assignable_user(user, allow_bot=True)
        return super().clean_user()

    def get_selected_group_ids(self) -> set[str]:
        if self.is_bound:
            field_name = self.add_prefix("groups")
            values = self.fields["groups"].widget.value_from_datadict(
                self.data, self.files, field_name
            )
            if values is None:
                return set()
            if isinstance(values, (list, tuple)):
                return {str(value) for value in values}
            return {str(values)}
        groups = self.initial.get("groups", ())
        return {str(group.pk) for group in groups}

    @staticmethod
    def get_limit_languages_field(group: Group) -> str:
        return f"limit_languages_{group.pk}"

    def get_limit_languages(self, group: Group):
        return self.cleaned_data[self.get_limit_languages_field(group)]

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        user = cleaned_data.get("user")
        groups = cleaned_data.get("groups")
        if user and groups:
            current_group_ids = set(
                user.groups.filter(defining_project=self.project).values_list(
                    "id", flat=True
                )
            )
            added_group_ids = set(groups.values_list("id", flat=True))
            if added_group_ids - current_group_ids:
                validate_team_assignable_user(user, allow_bot=True)
            for group in groups:
                limit_languages = cleaned_data.get(
                    self.get_limit_languages_field(group)
                )
                if limit_languages is None:
                    continue
                validate_admin_team_assignment(
                    user, group, limit_languages=list(limit_languages)
                )
        if user and user.is_bot and not groups:
            raise ValidationError(
                gettext_lazy("At least one team is required for a project token.")
            )
        return cleaned_data


class ProjectFilterForm(forms.Form):
    owned = UserField(required=False, allow_email=False, username_first=True)
    watched = UserField(required=False, allow_email=False, username_first=True)

    def __init__(self, user: User, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_profile_user(self, field: str) -> User | None:
        user = self.cleaned_data[field]
        if user is not None and not can_view_profile(self.user, user):
            raise ValidationError(gettext("Could not find any such user."))
        return user

    def clean_owned(self) -> User | None:
        return self.clean_profile_user("owned")

    def clean_watched(self) -> User | None:
        return self.clean_profile_user("watched")


class WorkflowSettingForm(FieldDocsMixin, forms.ModelForm):
    enable = forms.BooleanField(
        label=gettext_lazy("Customize translation workflow for this language"),
        help_text=gettext_lazy(
            "The translation workflow is configured at project and component. "
            "By enabling customization here, you override these settings for this language."
        ),
        required=False,
        initial=False,
    )

    class Meta:
        model = WorkflowSetting
        widgets = {"source_language": SortedSelect}  # ruff: ignore[mutable-class-default]
        # ruff: ignore[mutable-class-default]
        fields = [
            "source_language",
            "translation_review",
            "restrict_direct_editing",
            "enable_suggestions",
            "suggestion_voting",
            "suggestion_autoaccept",
        ]

    def __init__(
        self,
        data=None,
        files=None,
        *,
        instance: WorkflowSetting | None = None,
        prefix=None,
        initial=None,
        project: Project | None = None,
        language: Language | None = None,
        **kwargs,
    ) -> None:
        if instance is not None:
            # The enable field indicates presence of the instance,
            # untoggling it removes it
            initial = {"enable": True}
        elif project is not None:
            # Default review setting based on the project one
            initial = {"translation_review": project.translation_review}

        self.project = project
        self.instance = instance
        super().__init__(
            data, files, instance=instance, initial=initial, prefix="workflow", **kwargs
        )
        if project is not None:
            self.instance.project = project
        if language is not None:
            self.instance.language = language
        if project is None:
            self.fields.pop("source_language")
        else:
            cast("forms.ModelChoiceField", self.fields["source_language"]).queryset = (
                Language.objects.filter(
                    Q(translation__component__in=project.child_components)
                    | Q(pk=self.instance.source_language_id)
                )
                .exclude(pk=self.instance.language_id)
                .distinct()
            )
        if self.project:
            enable_field = self.fields["enable"]
            enable_field.label = gettext(
                "Customize translation workflow for this language in this project"
            )
            enable_field.help_text = gettext(
                "The translation workflow is configured at project, component, and language. "
                "By enabling customization here, you override these settings for this language in this project."
            )

        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Field("enable", template="bootstrap5/layout/switch.html"),
            ContextDiv(
                template="snippets/form-description.html",
                context={
                    "description_id": "workflow-enable-hint",
                    "description_class": "text-muted",
                    "description": gettext(
                        "Turn on customization above to change these settings."
                    ),
                },
            ),
            Div(
                *([Field("source_language")] if project is not None else []),
                Field("translation_review"),
                Field("restrict_direct_editing"),
                Field("enable_suggestions"),
                Field("suggestion_voting"),
                Field("suggestion_autoaccept"),
                css_id="workflow-enable-target",
            ),
        )

    def save(self, commit: bool = True):
        if self.cleaned_data["enable"]:
            return super().save(commit=commit)
        if self.instance and self.instance.pk:
            # Validation can clear an omitted source field on a disable request.
            # Deletion signals need the stored dependency, not the form value.
            self.instance.refresh_from_db(fields=["source_language"])
            self.instance.delete()
            self.instance = None
        return self.instance

    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        name = cast("forms.BoundField", field).name
        if name == "enable":
            return ("workflows", "workflow-customization")
        if name == "source_language":
            return ("workflows", "workflow-source-language")
        return None
