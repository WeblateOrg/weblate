# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any, ClassVar, TypedDict, cast
from urllib.parse import urlparse

import regex
from crispy_forms.helper import FormHelper
from crispy_forms.layout import Field, Layout
from django import forms
from django.http import QueryDict
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy, ngettext, pgettext_lazy
from lxml.cssselect import CSSSelector

from weblate.addons.base import (
    CHANGE_EVENT_FILTER_ALL,
    CHANGE_EVENT_FILTER_CONTENT,
    CHANGE_EVENT_FILTER_CUSTOM,
    BaseAddon,
    get_change_event_filter,
)
from weblate.addons.defaults import (
    DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
    DEFAULT_FEDORA_MESSAGING_CONNECTION_TIMEOUT,
    DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
    DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
)
from weblate.addons.gettext_rules import resolve_data_dirs, validate_data_dirs
from weblate.addons.utils import is_remote_cdn_source
from weblate.formats.models import FILE_FORMATS
from weblate.trans.actions import ActionEvents
from weblate.trans.discovery import (
    ComponentDiscovery,
    DetectedDiscoveryPresets,
    get_component_detected_discovery_presets,
    get_detected_discovery_preset_values_key,
    validate_discovery_exclusions,
)
from weblate.trans.forms import AutoForm, BulkEditForm
from weblate.trans.models import Translation
from weblate.utils.change_origin import acting_user_context, get_acting_user
from weblate.utils.files import is_path_within_resolved_directory
from weblate.utils.forms import (
    CachedModelChoiceField,
    ContextDiv,
    FormFieldGroup,
    SortedSelectMultiple,
    WeblateServiceURLField,
)
from weblate.utils.regex import (
    DEFAULT_LANGUAGE_REGEX,
    compile_generated_regex,
    compile_regex,
    regex_match,
    regex_sub,
)
from weblate.utils.render import (
    validate_render,
    validate_render_mock,
    validate_render_translation,
)
from weblate.utils.stats import DummyTranslationStats
from weblate.utils.validators import (
    validate_fedora_messaging_url,
    validate_filename,
    validate_re,
    validate_re_nonempty,
    validate_restricted_asset_url,
    validate_webhook_secret_string,
    validate_webhook_url,
)

if TYPE_CHECKING:
    from weblate.addons.autotranslate import (
        AutoTranslateAddon,
        AutoTranslateAddonStoredConfiguration,
    )
    from weblate.addons.cdn import (  # ruff: ignore[unused-import]
        CDNJSAddon,
    )
    from weblate.addons.consistency import (
        LanguageConsistencyAddon,  # ruff: ignore[unused-import]
    )
    from weblate.addons.generate import (
        GenerateFileAddon,  # ruff: ignore[unused-import]
        GenerateFileAddonConfiguration,
    )
    from weblate.addons.gettext import MesonAddon
    from weblate.addons.git import (
        GitSquashAddon,  # ruff: ignore[unused-import]
        GitSquashAddonStoredConfiguration,
    )
    from weblate.addons.models import Addon
    from weblate.addons.properties import (
        PropertiesSortAddon,  # ruff: ignore[unused-import]
        PropertiesSortAddonStoredConfiguration,
    )
    from weblate.auth.models import User
    from weblate.trans.discovery import (
        DetectedDiscoveryPreset,
        DetectedDiscoveryPresetValues,
    )
    from weblate.trans.models import Component, Project


class BuiltinDiscoveryUIPreset(TypedDict):
    id: str
    kind: str
    title: str
    details: str
    file_format_label: str
    base_file_label: str
    examples: tuple[str, ...]
    label: str
    description: str
    values: DetectedDiscoveryPresetValues


class BaseAddonForm[StoredConfigurationT, AddonT: BaseAddon](forms.Form):
    public_configuration_fields: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        user: User | None,
        addon: AddonT,
        instance: Addon | None = None,
        *args,
        **kwargs,
    ) -> None:
        self._addon: AddonT = addon
        self.user = user
        forms.Form.__init__(self, *args, **kwargs)

    def serialize_form(self) -> StoredConfigurationT:
        return cast("StoredConfigurationT", self.cleaned_data)

    def save(self):
        with acting_user_context(
            self.user if self.user is not None else get_acting_user()
        ):
            self._addon.configure(self.serialize_form())
            return self._addon.instance


class GenerateMoForm(BaseAddonForm):
    public_configuration_fields = frozenset({"fuzzy", "path"})

    path = forms.CharField(
        label=gettext_lazy("Path of generated MO file"),
        required=False,
        initial="{{ filename|stripext }}.mo",
        help_text=gettext_lazy(
            "If not specified, the location of the PO file will be used."
        ),
    )
    fuzzy = forms.BooleanField(
        label=gettext_lazy("Include strings needing editing"),
        required=False,
        help_text=gettext_lazy(
            "Strings needing editing (fuzzy) are typically not ready for use as translations."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            Field("fuzzy"),
            Field("path"),
            ContextDiv(
                template="addons/generatemo_help.html", context={"user": self.user}
            ),
        )

    def test_render(self, value) -> None:
        validate_render_translation(value)

    def clean_path(self):
        self.test_render(self.cleaned_data["path"])
        validate_filename(self.cleaned_data["path"])
        return self.cleaned_data["path"]


class BaseExtractPotForm(BaseAddonForm):
    public_configuration_fields = frozenset(
        {"interval", "location_mode", "normalize_header"}
    )

    interval = forms.ChoiceField(
        label=gettext_lazy("Update frequency"),
        choices=(
            ("daily", gettext_lazy("Daily")),
            ("weekly", gettext_lazy("Weekly")),
            ("monthly", gettext_lazy("Monthly")),
        ),
        initial="weekly",
        required=True,
        help_text=gettext_lazy(
            "How often the add-on should update the POT file when the component is refreshed."
        ),
    )
    normalize_header = forms.BooleanField(
        label=gettext_lazy("Normalize POT header"),
        required=False,
        initial=False,
        help_text=gettext_lazy(
            "Updates gettext headers and replaces placeholder POT comments."
        ),
    )
    update_po_files = forms.BooleanField(
        label=gettext_lazy("Update PO files using msgmerge"),
        required=False,
        initial=True,
        widget=forms.HiddenInput(),
        help_text=gettext_lazy(
            "Ensures the msgmerge add-on is installed and triggers it after the POT file is updated."
        ),
    )
    location_mode = forms.ChoiceField(
        label=gettext_lazy("Source locations"),
        choices=(
            ("file", gettext_lazy("Use file format settings")),
            ("keep", gettext_lazy("Extract locations to the POT file")),
            ("omit", gettext_lazy("Do not extract locations")),
        ),
        required=True,
        initial="file",
        help_text=gettext_lazy(
            "Choose how extraction writes source locations to the POT file. "
            "Use this to keep locations in the template while omitting them "
            "from translated PO files."
        ),
    )

    @staticmethod
    def ensure_default_bound_value(data, key: str, value: str):
        if data is None or key in data:
            return data
        if hasattr(data, "copy"):
            data = data.copy()
            if hasattr(data, "setlist"):
                data.setlist(key, [value])
            else:
                data[key] = value
        return data

    def __init__(self, *args, **kwargs) -> None:
        data = self.ensure_default_bound_value(
            kwargs.get("data"), "location_mode", "file"
        )
        if data is not None:
            kwargs["data"] = data
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        if self._addon.instance.pk is None and not self._addon.documentation_build:
            self.fields["update_po_files"].widget = forms.CheckboxInput()
        self.helper.layout = Layout(
            Field("interval"),
            Field("normalize_header"),
            Field("update_po_files"),
            Field("location_mode"),
        )

    def serialize_form(self):
        data = dict(super().serialize_form())
        update_po_files = data.pop("update_po_files", False)
        if self._addon.instance.pk is None and update_po_files:
            data["_install_msgmerge"] = True
        return data


class KeywordField(forms.CharField):
    def prepare_value(self, value: object) -> object:
        if isinstance(value, list) and all(
            isinstance(keyword, str) for keyword in value
        ):
            return "\n".join(value)
        return super().prepare_value(value)

    def to_python(self, value: object) -> str | None:
        if isinstance(value, list):
            if not all(isinstance(keyword, str) for keyword in value):
                raise forms.ValidationError(
                    gettext("Keyword entries have to be strings.")
                )
            value = "\n".join(value)
        return super().to_python(value)


class GettextDataDirsField(forms.CharField):
    def prepare_value(self, value: object) -> object:
        if isinstance(value, list):
            return "\n".join(validate_data_dirs(value))
        return super().prepare_value(value)

    def to_python(self, value: object) -> str | None:
        if isinstance(value, list):
            value = "\n".join(validate_data_dirs(value))
        return super().to_python(value)


class BaseXgettextExtractPotForm(BaseExtractPotForm):
    public_configuration_fields = BaseExtractPotForm.public_configuration_fields | {
        "checks",
        "data_dirs",
        "comment_mode",
        "comment_tag",
        "keyword",
        "keyword_exclusive",
    }

    data_dirs = GettextDataDirsField(
        label=gettext_lazy("ITS data directories"),
        required=False,
        widget=forms.Textarea(),
        help_text=gettext_lazy(
            "Newline-separated repository-relative directories containing an its "
            "subdirectory, for example po for po/its. Earlier directories override "
            "later directories and bundled rules."
        ),
    )

    COMMENT_MODE_CHOICES = (
        ("off", gettext_lazy("Do not extract comments")),
        ("all", gettext_lazy("Extract all comments")),
        ("tagged", gettext_lazy("Extract comments with tag")),
    )
    CHECK_CHOICES = (
        ("ellipsis-unicode", "ellipsis-unicode"),
        ("space-ellipsis", "space-ellipsis"),
        ("quote-unicode", "quote-unicode"),
        ("bullet-unicode", "bullet-unicode"),
    )
    comment_mode = forms.ChoiceField(
        label=gettext_lazy("Code comments"),
        choices=COMMENT_MODE_CHOICES,
        required=True,
        initial="off",
        help_text=gettext_lazy(
            "Choose whether xgettext should extract no comments, all comments, "
            "or only comments marked with a specific tag."
        ),
    )
    comment_tag = forms.CharField(
        label=gettext_lazy("Comment tag"),
        required=False,
        help_text=gettext_lazy(
            "Tag passed to xgettext for comment extraction when using tagged "
            "comment mode."
        ),
    )
    checks = forms.MultipleChoiceField(
        label=gettext_lazy("xgettext checks"),
        choices=CHECK_CHOICES,
        required=False,
        widget=forms.SelectMultiple(),
        help_text=gettext_lazy(
            "Additional xgettext validation checks to enable for extracted messages."
        ),
    )
    keyword = KeywordField(
        label=gettext_lazy("Additional keywords"),
        required=False,
        widget=forms.Textarea(),
        help_text=gettext_lazy(
            "Newline-separated extra keywords passed to xgettext using --keyword."
        ),
    )
    keyword_exclusive = forms.BooleanField(
        label=gettext_lazy("Use keywords exclusively"),
        required=False,
        help_text=gettext_lazy(
            "When enabled, passes --keyword without a value to xgettext before "
            "the additional keyword, disabling all default keywords so that only "
            "the keyword specified above is recognized."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        data = self.ensure_default_bound_value(
            kwargs.get("data"), "comment_mode", "off"
        )
        if data is not None:
            kwargs["data"] = data
        super().__init__(*args, **kwargs)

    @staticmethod
    def get_extraction_field_groups() -> list[FormFieldGroup]:
        return [
            FormFieldGroup(
                gettext_lazy("Comment extraction"), ("comment_mode", "comment_tag")
            ),
            FormFieldGroup(gettext_lazy("Keywords"), ("keyword", "keyword_exclusive")),
            FormFieldGroup(
                gettext_lazy("Checks and ITS data"), ("checks", "data_dirs")
            ),
        ]

    @staticmethod
    def get_update_field_group() -> FormFieldGroup:
        return FormFieldGroup(
            gettext_lazy("Update behavior"),
            ("interval", "normalize_header", "update_po_files", "location_mode"),
        )

    def clean_data_dirs(self) -> list[str]:
        names = validate_data_dirs(
            [
                line.strip()
                for line in self.cleaned_data.get("data_dirs", "").splitlines()
                if line.strip()
            ]
        )
        component = self._addon.instance.component
        if component is not None:
            resolve_data_dirs(Path(component.full_path), names)
        return names

    def clean_xgettext_options(self, cleaned_data: dict[str, Any]) -> dict[str, Any]:
        comment_mode = cleaned_data.get("comment_mode", "off")
        comment_tag = cleaned_data.get("comment_tag", "").strip()
        if comment_mode == "tagged":
            if not comment_tag:
                self.add_error("comment_tag", gettext("This field is required."))
        else:
            comment_tag = ""
        cleaned_data["comment_tag"] = comment_tag
        cleaned_data["keyword"] = self.parse_keywords(cleaned_data.get("keyword", ""))
        keyword_exclusive = bool(cleaned_data.get("keyword_exclusive"))
        if keyword_exclusive and not cleaned_data["keyword"]:
            self.add_error(
                "keyword_exclusive",
                gettext(
                    "An additional keyword is required when using keywords exclusively."
                ),
            )
        cleaned_data["keyword_exclusive"] = keyword_exclusive
        cleaned_data["location_mode"] = cleaned_data.get("location_mode", "file")
        return cleaned_data

    @staticmethod
    def parse_keywords(value: str) -> list[str]:
        return [line.strip() for line in value.splitlines() if line.strip()]


class XgettextExtractPotForm(BaseXgettextExtractPotForm):
    public_configuration_fields = (
        BaseXgettextExtractPotForm.public_configuration_fields
        | {"input_mode", "language", "potfiles_path", "source_patterns"}
    )

    input_mode = forms.ChoiceField(
        label=gettext_lazy("Input source"),
        choices=(
            ("patterns", gettext_lazy("Source file patterns")),
            ("potfiles", gettext_lazy("POTFILES manifest")),
        ),
        required=True,
        initial="patterns",
        help_text=gettext_lazy(
            "Choose whether xgettext should read source files from glob patterns "
            "or from a POTFILES/POTFILES.in manifest."
        ),
    )
    language = forms.CharField(
        label=gettext_lazy("xgettext language"),
        required=False,
        initial="",
        help_text=gettext_lazy(
            "Programming language passed to xgettext, for example Python or C. "
            "Leave blank to let xgettext guess the language from file extensions."
        ),
    )
    source_patterns = forms.CharField(
        label=gettext_lazy("Source file patterns"),
        required=False,
        widget=forms.Textarea(),
        help_text=gettext_lazy(
            "Newline-separated repository-relative glob patterns for files to "
            "extract with xgettext."
        ),
    )
    potfiles_path = forms.CharField(
        label=gettext_lazy("POTFILES path"),
        required=False,
        initial="",
        help_text=gettext_lazy(
            "Repository-relative path to POTFILES or POTFILES.in. Entries are "
            "resolved relative to the repository root. If present next to the "
            "manifest, POTFILES.skip excludes listed files from extraction."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        data = self.ensure_default_bound_value(
            kwargs.get("data"), "input_mode", "patterns"
        )
        if data is not None:
            source_patterns = data.get("source_patterns")
            if isinstance(source_patterns, list):
                data = data.copy()
                data["source_patterns"] = "\n".join(source_patterns)
            kwargs["data"] = data
        super().__init__(*args, **kwargs)
        self.helper.layout = Layout(
            *(group.as_fieldset(self) for group in self.get_field_groups())
        )

    def get_field_groups(self) -> list[FormFieldGroup]:
        return [
            self.get_update_field_group(),
            FormFieldGroup(
                gettext_lazy("Input files"),
                ("input_mode", "language", "source_patterns", "potfiles_path"),
            ),
            *self.get_extraction_field_groups(),
        ]

    @staticmethod
    def parse_patterns(value: str) -> list[str]:
        return [line.strip() for line in value.splitlines() if line.strip()]

    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned_data = self.cleaned_data
        input_mode = cleaned_data.get("input_mode", "patterns")
        patterns = self.parse_patterns(cleaned_data.get("source_patterns", ""))
        potfiles_path = cleaned_data.get("potfiles_path", "").strip()
        if input_mode == "patterns":
            if not patterns:
                self.add_error("source_patterns", gettext("This field is required."))
            for pattern in patterns:
                validate_filename(pattern)
            cleaned_data["source_patterns"] = patterns
            cleaned_data["potfiles_path"] = ""
        else:
            if not potfiles_path:
                self.add_error("potfiles_path", gettext("This field is required."))
            else:
                validate_filename(potfiles_path)
                component = self._addon.instance.component
                if component is not None:
                    component_root = Path(component.full_path).resolve(strict=False)
                    manifest = Path(component.full_path) / potfiles_path
                    if not is_path_within_resolved_directory(manifest, component_root):
                        self.add_error(
                            "potfiles_path",
                            gettext("Invalid symbolic link in a repository."),
                        )
                    else:
                        try:
                            component.check_file_is_valid(str(manifest))
                        except forms.ValidationError as error:
                            self.add_error("potfiles_path", error)
                        else:
                            if manifest.is_dir():
                                self.add_error(
                                    "potfiles_path",
                                    gettext("POTFILES path has to point to a file."),
                                )
            cleaned_data["source_patterns"] = []
            cleaned_data["potfiles_path"] = potfiles_path
        return self.clean_xgettext_options(cleaned_data)


class MesonExtractPotForm(BaseXgettextExtractPotForm):
    public_configuration_fields = (
        BaseXgettextExtractPotForm.public_configuration_fields | {"preset"}
    )

    preset = forms.ChoiceField(
        label=gettext_lazy("Meson preset"),
        choices=(("glib", gettext_lazy("GLib")),),
        required=True,
        initial="glib",
        help_text=gettext_lazy(
            "Built-in xgettext argument preset matching Meson gettext integration. "
            "The GLib preset adds the keyword and format-flag options used by "
            "Meson's gettext helper."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper.layout = Layout(
            *(group.as_fieldset(self) for group in self.get_field_groups())
        )

    def get_field_groups(self) -> list[FormFieldGroup]:
        return [
            self.get_update_field_group(),
            FormFieldGroup(gettext_lazy("Meson preset"), ("preset",)),
            *self.get_extraction_field_groups(),
        ]

    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned_data = self.clean_xgettext_options(self.cleaned_data)
        component = self._addon.instance.component
        if component is None:
            return cleaned_data
        addon = cast("MesonAddon", self._addon)
        if not addon.is_meson_layout(component):
            self.add_error(
                None,
                gettext(
                    "The Meson add-on expects a Meson gettext directory with "
                    "meson.build and POTFILES or POTFILES.in."
                ),
            )
        return cleaned_data


class DjangoExtractPotForm(BaseExtractPotForm):
    public_configuration_fields = BaseExtractPotForm.public_configuration_fields | {
        "excluded_source_directories"
    }

    excluded_source_directories = forms.CharField(
        label=gettext_lazy("Excluded source directories"),
        required=False,
        widget=forms.Textarea(),
        help_text=gettext_lazy(
            "Repository-relative directories to skip during extraction, one per line."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper.layout.append(Field("excluded_source_directories"))

    def clean_excluded_source_directories(self) -> str:
        directories = [
            line.strip()
            for line in self.cleaned_data["excluded_source_directories"].splitlines()
            if line.strip()
        ]
        for directory in directories:
            windows_path = PureWindowsPath(directory)
            if directory in {".", ".."} or windows_path.drive or "\\" in directory:
                raise forms.ValidationError(
                    gettext("Enter a repository-relative directory path.")
                )
            validate_filename(directory)
        return "\n".join(dict.fromkeys(directories))

    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned_data = self.cleaned_data
        component = self._addon.instance.component
        if component is None:
            return cleaned_data
        if not component.is_gettext_po_template():
            self.add_error(
                None,
                gettext(
                    "The component has to define a gettext template for new translations."
                ),
            )
            return cleaned_data
        if Path(component.new_base).stem not in {"django", "djangojs"}:
            self.add_error(
                None,
                gettext(
                    "The Django add-on expects the template for new translations to "
                    'be named "django.pot", "djangojs.pot", "django.po", '
                    'or "djangojs.po".'
                ),
            )
        return cleaned_data


class SphinxExtractPotForm(BaseExtractPotForm):
    public_configuration_fields = BaseExtractPotForm.public_configuration_fields | {
        "filter_mode"
    }

    filter_mode = forms.ChoiceField(
        label=gettext_lazy("Filtering"),
        choices=(
            ("none", pgettext_lazy("None filtering", "None")),
            ("weblate_docs", gettext_lazy("Weblate documentation")),
        ),
        initial="none",
        required=False,
        help_text=gettext_lazy(
            "Optionally remove strings that are not useful to translate after Sphinx extraction."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper.layout = Layout(
            Field("interval"),
            Field("normalize_header"),
            Field("update_po_files"),
            Field("location_mode"),
            Field("filter_mode"),
        )

    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned_data = self.cleaned_data
        component = self._addon.instance.component
        if component is None:
            return cleaned_data
        if not component.new_base.endswith(".pot"):
            self.add_error(
                None,
                gettext(
                    "The Sphinx add-on expects the template for new translations "
                    "to be a .pot file."
                ),
            )
            return cleaned_data
        template = Path(component.new_base)
        parts = template.parts
        if "locales" not in parts:
            self.add_error(
                None,
                gettext(
                    "The Sphinx add-on expects the template for new translations "
                    'to live in a "locales" directory.'
                ),
            )
            return cleaned_data
        locales_index = parts.index("locales")
        source_parts = parts[:locales_index]
        if source_parts:
            component_root = Path(component.full_path)
            source_dir = component_root.joinpath(*source_parts)
            try:
                component.check_file_is_valid(str(source_dir))
            except forms.ValidationError:
                self.add_error(
                    None,
                    gettext("Could not determine Sphinx source directory."),
                )
            else:
                if not source_dir.is_dir():
                    self.add_error(
                        None,
                        gettext("Could not determine Sphinx source directory."),
                    )
        return cleaned_data


class GenerateForm(
    BaseAddonForm["GenerateFileAddonConfiguration", "GenerateFileAddon"]
):
    public_configuration_fields = frozenset({"filename", "scope"})

    scope = forms.ChoiceField(
        label=gettext_lazy("Output scope"),
        choices=(
            ("translation", gettext_lazy("One file per translation")),
            ("component", gettext_lazy("One file per component")),
        ),
        initial="translation",
        required=False,
    )

    def clean_scope(self):
        return self.cleaned_data["scope"] or "translation"

    filename = forms.CharField(
        label=gettext_lazy("Name of generated file"), required=True
    )
    template = forms.CharField(
        widget=forms.Textarea(),
        label=gettext_lazy("Content of generated file"),
        required=True,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            Field("scope"),
            Field("filename"),
            Field("template"),
            ContextDiv(
                template="addons/generate_help.html", context={"user": self.user}
            ),
        )

    def test_render(self, value: str, *, filename: bool = False) -> None:
        if self.cleaned_data.get("scope") == "component" and filename:
            validate_render_mock(value)
        elif self.cleaned_data.get("scope") == "component":
            validate_render_mock(
                value,
                translations=[
                    {
                        "language_code": "cs",
                        "language_name": "Czech",
                        "language_native_name": "Čeština",
                        "language_direction": "ltr",
                        "filename": "cs.po",
                        "url": "https://example.com/cs/",
                        "is_source": False,
                        "stats": DummyTranslationStats(None).get_data(),
                    }
                ],
            )
        else:
            validate_render_translation(value)

    def clean_filename(self):
        self.test_render(self.cleaned_data["filename"], filename=True)
        validate_filename(self.cleaned_data["filename"])
        return self.cleaned_data["filename"]

    def clean_template(self):
        self.test_render(self.cleaned_data["template"])
        return self.cleaned_data["template"]

    def serialize_form(self) -> GenerateFileAddonConfiguration:
        return {
            "scope": self.cleaned_data["scope"],
            "filename": self.cleaned_data["filename"],
            "template": self.cleaned_data["template"],
        }


class GitSquashForm(
    BaseAddonForm["GitSquashAddonStoredConfiguration", "GitSquashAddon"]
):
    public_configuration_fields = frozenset({"append_trailers", "squash"})

    squash = forms.ChoiceField(
        label=gettext_lazy("Commit squashing"),
        widget=forms.RadioSelect,
        choices=(
            ("all", gettext_lazy("All commits into one")),
            ("language", gettext_lazy("Per language")),
            ("file", gettext_lazy("Per file")),
            ("author", gettext_lazy("Per author")),
            ("author-language", gettext_lazy("Per author and language")),
        ),
        initial="all",
        required=True,
    )
    append_trailers = forms.BooleanField(
        label=gettext_lazy("Append trailers to squashed commit message"),
        required=False,
        initial=True,
        help_text=gettext_lazy(
            "Trailer lines are lines that look similar to RFC 822 e-mail "
            "headers, at the end of the otherwise free-form part of a commit "
            "message, such as 'Co-authored-by: …'."
        ),
    )
    commit_message = forms.CharField(
        label=gettext_lazy("Commit message"),
        widget=forms.Textarea(),
        required=False,
        help_text=gettext_lazy(
            "This commit message will be used instead of the combined commit "
            "messages from the squashed commits."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            Field("squash"),
            Field("append_trailers"),
            Field("commit_message"),
            ContextDiv(template="addons/squash_help.html", context={"user": self.user}),
        )

    def serialize_form(self) -> GitSquashAddonStoredConfiguration:
        return {
            "squash": self.cleaned_data["squash"],
            "append_trailers": self.cleaned_data["append_trailers"],
            "commit_message": self.cleaned_data["commit_message"],
        }


class RemoveForm(BaseAddonForm):
    public_configuration_fields = frozenset({"age"})

    age = forms.IntegerField(
        label=gettext_lazy("Days to keep"), min_value=0, initial=30, required=True
    )


class RemoveSuggestionForm(RemoveForm):
    public_configuration_fields = RemoveForm.public_configuration_fields | {"votes"}

    votes = forms.IntegerField(
        label=gettext_lazy("Voting threshold"),
        initial=0,
        required=False,
        help_text=gettext_lazy(
            "Threshold for removal. Leave empty to remove suggestions regardless of "
            "votes. This field has no effect with voting turned off."
        ),
    )


class LanguageConsistencyPreviewForm(
    BaseAddonForm[dict[str, object], "LanguageConsistencyAddon"]
):
    confirm = forms.BooleanField(
        label=gettext_lazy("I confirm the above actions look correct"),
        required=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            ContextDiv(
                template="addons/language_consistency_preview.html",
                context={
                    "preview": self._addon.get_installation_preview(),
                    "warning": self._addon.get_preview_warning(),
                    "user": self.user,
                },
            ),
            Field("confirm"),
        )

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        if not cleaned_data.get("confirm"):
            raise forms.ValidationError(
                gettext("Please review and confirm the missing language changes.")
            )
        return cleaned_data

    def serialize_form(self):
        return {}


class BranchDiscoveryForm(BaseAddonForm):
    public_configuration_fields = frozenset({"match", "exclude"})

    match = forms.CharField(
        label=gettext_lazy("Branches to include"),
        help_text=gettext_lazy(
            "Enter a wildcard pattern to match the full branch name."
        ),
        initial="*",
        max_length=200,
    )
    exclude = forms.CharField(
        label=gettext_lazy("Branches to exclude"),
        help_text=gettext_lazy("Enter one wildcard pattern per line."),
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=2000,
        required=False,
    )


DISCOVERY_COMPONENT_PLACEHOLDER = regex.compile(r"{{\s*component\s*}}")


class DiscoveryForm(BaseAddonForm):
    public_configuration_fields = frozenset(
        {
            "base_file_template",
            "copy_addons",
            "discovery_method",
            "include",
            "exclude",
            "file_format",
            "filemask_template",
            "intermediate_template",
            "language_regex",
            "match",
            "name_template",
            "new_base_template",
            "remove",
        }
    )

    COMPONENT_TEMPLATE_SENTINELS: ClassVar[tuple[str, ...]] = (
        "alpha",
        "bravo12",
        "charlie_xyz",
        "Q",
    )
    DETECTED_PRESET_ID_PREFIX: ClassVar[str] = "detected-"
    PRESET_VALUE_FIELDS: ClassVar[tuple[str, ...]] = (
        "discovery_method",
        "include",
        "exclude",
        "match",
        "file_format",
        "name_template",
        "base_file_template",
        "new_base_template",
        "intermediate_template",
        "filemask_template",
        "language_regex",
    )
    PRESET_FILENAME_LANGUAGE = "filename-language"
    PRESET_FOLDER_PER_LANGUAGE = "folder-per-language"
    PRESET_GETTEXT_LOCALES = "gettext-locales"
    PRESET_COMPLEX_FILENAMES = "complex-filenames"
    PRESET_REPEATED_LANGUAGE = "repeated-language"
    PRESET_SPLIT_ANDROID = "split-android-strings"
    PRESET_MULTIPLE_PATHS = "multiple-paths"
    PRESETS: ClassVar[dict[str, DetectedDiscoveryPresetValues]] = {
        PRESET_FOLDER_PER_LANGUAGE: {
            "match": r"(?P<language>[^/.]*)/(?P<component>[^/]*)\.po",
            "file_format": "po",
            "name_template": "{{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
        PRESET_GETTEXT_LOCALES: {
            "match": r"locale/(?P<language>[^/.]*)/LC_MESSAGES/(?P<component>[^/]*)\.po",
            "file_format": "po",
            "name_template": "{{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
        PRESET_COMPLEX_FILENAMES: {
            "match": r"src/locale/(?P<component>[^/]*)\.(?P<language>[^/.]*)\.po",
            "file_format": "po",
            "name_template": "{{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
        PRESET_FILENAME_LANGUAGE: {
            "match": r"(?:(?P<path>.*/))?(?P<component>.+?)_(?P<language>[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]+)*)\.(?P<extension>[^/.]+)",
            "file_format": "",
            "name_template": "{{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
        PRESET_REPEATED_LANGUAGE: {
            "match": r"locale/(?P<language>[^/.]*)/(?P<component>[^/]*)/(?P=language)\.po",
            "file_format": "po",
            "name_template": "{{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
        PRESET_SPLIT_ANDROID: {
            "match": r"res/values-(?P<language>[^/.]*)/strings-(?P<component>[^/]*)\.xml",
            "file_format": "aresource",
            "name_template": "{{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
        PRESET_MULTIPLE_PATHS: {
            "match": r"(?P<originalHierarchy>.+/)(?P<component>[^/]*)/src/main/resources/ApplicationResources_(?P<language>[^/.]*)\.properties",
            "file_format": "properties",
            "name_template": "{{ originalHierarchy }}: {{ component }}",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "",
            "language_regex": DEFAULT_LANGUAGE_REGEX,
        },
    }

    discovery_method = forms.ChoiceField(
        label=gettext_lazy("Discovery method"),
        choices=(
            ("regex", gettext_lazy("Regular expression")),
            ("format", gettext_lazy("File format")),
        ),
        initial="regex",
        required=False,
        help_text=gettext_lazy(
            "Discover components using a regular expression or automatically detect files of the selected format."
        ),
    )
    include = forms.CharField(
        label=gettext_lazy("Included paths"),
        required=False,
        validators=[validate_re],
        help_text=gettext_lazy(
            "Optional regular expression matching the entire repository-relative base path or file mask in file format mode."
        ),
    )
    exclude = forms.CharField(
        label=gettext_lazy("Excluded paths"),
        required=False,
        strip=False,
        widget=forms.Textarea(attrs={"rows": 3, "spellcheck": "false"}),
        validators=[validate_discovery_exclusions],
        help_text=gettext_lazy(
            "Enter one regular expression per line. Each matches a complete repository-relative path. Excluding a path keeps existing components."
        ),
    )
    match = forms.CharField(
        label=gettext_lazy("Regular expression to match translation files against"),
        required=True,
        help_text=gettext_lazy(
            "The regular expression must define a named group for component. "
            "Also define a named group for language when matching translation files. "
            "When the file mask is set, omit language and match the "
            "monolingual base or new base file instead. "
            "An optional category named group places newly discovered "
            "components into that category path."
        ),
    )
    file_format = forms.ChoiceField(
        label=gettext_lazy("File format"),
        choices=FILE_FORMATS.get_choices(empty=True),
        initial="",
        required=True,
    )
    name_template = forms.CharField(
        label=gettext_lazy("Customize the component name"),
        initial="{{ component }}",
        required=True,
        help_text=gettext_lazy(
            "In regular expression mode, include {{ component }}. In file format mode, use {{ component }}, {{ filename }}, {{ stem }}, {{ directory }} or {{ path }}."
        ),
    )
    base_file_template = forms.CharField(
        label=gettext_lazy("Define the monolingual base filename"),
        initial="",
        required=False,
        help_text=gettext_lazy(
            "Leave empty for bilingual translation files. When set, this template must include {{ component }}."
        ),
    )
    new_base_template = forms.CharField(
        label=gettext_lazy("Define the base file for new translations"),
        initial="",
        required=False,
        help_text=gettext_lazy(
            "Filename of file used for creating new translations. "
            "For gettext choose .pot file. This template must include {{ component }}."
        ),
    )
    intermediate_template = forms.CharField(
        label=gettext_lazy("Intermediate language file"),
        initial="",
        required=False,
        help_text=gettext_lazy(
            "Filename of intermediate translation file. In most cases "
            "this is a translation file provided by developers and is "
            "used when creating actual source strings. This template must include {{ component }}."
        ),
    )
    filemask_template = forms.CharField(
        label=gettext_lazy("Define the file mask"),
        initial="",
        required=False,
        help_text=gettext_lazy(
            "Leave empty to match translation files directly. When set, discovery "
            "matches the monolingual base or new base file and uses this template "
            "as the file mask. Include a language wildcard and "
            "{{ component }}, for example locale/*/{{ component }}.po or "
            "docs/{{ component }}_*.md."
        ),
    )

    language_regex = forms.CharField(
        label=gettext_lazy("Language filter"),
        max_length=200,
        initial=DEFAULT_LANGUAGE_REGEX,
        validators=[validate_re_nonempty],
        help_text=gettext_lazy(
            "Regular expression to filter "
            "translation files against when scanning for file mask."
        ),
    )
    copy_addons = forms.BooleanField(
        label=gettext_lazy(
            "Clone add-ons from the main component to the newly created ones"
        ),
        required=False,
        initial=True,
    )
    remove = forms.BooleanField(
        label=gettext_lazy("Remove components for inexistent files"), required=False
    )
    confirm = forms.BooleanField(
        label=gettext_lazy("I confirm the above matches look correct"),
        required=False,
        widget=forms.HiddenInput,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.by_format = self.data.get("discovery_method") == "format"
        if self.is_bound:
            data = (
                self.data.copy()
                if isinstance(self.data, QueryDict)
                else dict(self.data)
            )
            if self.by_format:
                for name in (
                    "match",
                    "base_file_template",
                    "new_base_template",
                    "intermediate_template",
                    "filemask_template",
                ):
                    data[name] = ""
                data["language_regex"] = DEFAULT_LANGUAGE_REGEX
                self.fields["match"].required = False
            else:
                data["include"] = ""
            self.data = data
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            *(group.as_fieldset(self) for group in self.get_field_groups())
        )
        if not self._addon.documentation_build and self.guided_preset_sections:
            self.helper.layout.insert(
                0,
                ContextDiv(
                    template="addons/discovery_presets.html",
                    context={
                        "guided_presets": self.guided_presets,
                        "guided_preset_sections": self.guided_preset_sections,
                        "preset_exclusions": self.data.get("preset_exclusions", ""),
                        "discovery_truncated": self.detected_discovery_presets.truncated,
                    },
                ),
            )
        if self.is_bound:
            # Perform form validation
            self.full_clean()
            # Show preview if form was submitted
            if self.cleaned_data.get("preview"):
                self.fields["confirm"].widget = forms.CheckboxInput()
                self.helper.layout.insert(0, Field("confirm"))
                created, matched, deleted, skipped = self.discovery.perform(
                    preview=True, remove=self.cleaned_data["remove"]
                )
                self.helper.layout.insert(
                    0,
                    ContextDiv(
                        template="addons/discovery_preview.html",
                        context={
                            "matches_created": created,
                            "excluded_paths": self.discovery.excluded,
                            "matches_matched": matched,
                            "matches_deleted": deleted,
                            "matches_errors": self.discovery.errors,
                            "matches_skipped": skipped,
                            "user": self.user,
                        },
                    ),
                )

    def get_field_groups(self) -> list[FormFieldGroup]:
        return [
            FormFieldGroup(
                gettext_lazy("File matching"),
                (
                    "discovery_method",
                    "file_format",
                    "match",
                    "include",
                    "exclude",
                    "language_regex",
                ),
            ),
            FormFieldGroup(
                gettext_lazy("Component naming and file templates"),
                (
                    "name_template",
                    "base_file_template",
                    "new_base_template",
                    "intermediate_template",
                    "filemask_template",
                ),
            ),
            FormFieldGroup(
                gettext_lazy("Component lifecycle"), ("copy_addons", "remove")
            ),
        ]

    def serialize_form(self):
        result = dict(self.cleaned_data)
        result.pop("confirm", None)
        result.pop("preview", None)
        return result

    @classmethod
    def render_builtin_ui_preset(
        cls,
        preset_id: str,
        label: str,
        description: str,
    ) -> BuiltinDiscoveryUIPreset:
        values = cls.PRESETS[preset_id]
        file_format_label = cls.render_preset_file_format_label(values)
        base_file_label = cls.render_preset_base_file_label(values)
        details = cls.render_preset_label_details(values)
        return {
            "id": preset_id,
            "kind": "generic",
            "title": label,
            "details": details,
            "file_format_label": file_format_label,
            "base_file_label": base_file_label,
            "examples": (),
            "label": gettext("Generic preset: %(name)s [%(details)s]")
            % {
                "name": label,
                "details": details,
            },
            "description": description,
            "values": values,
        }

    @staticmethod
    def render_preset_file_format_label(values: DetectedDiscoveryPresetValues) -> str:
        file_format = values.get("file_format", "")
        if not file_format:
            return gettext("format not preset")
        if file_format in FILE_FORMATS:
            return str(FILE_FORMATS[file_format].name)
        return file_format

    @staticmethod
    def render_preset_base_file_label(values: DetectedDiscoveryPresetValues) -> str:
        if values.get("discovery_method") == "format":
            return gettext("Automatically detect file masks and base files.")
        if base_file_template := values.get("base_file_template", ""):
            return gettext("monolingual base: %(base)s") % {
                "base": DiscoveryForm.render_preset_template_label(base_file_template)
            }
        return gettext("no monolingual base")

    @staticmethod
    def render_preset_template_label(value: str) -> str:
        return regex_sub(DISCOVERY_COMPONENT_PLACEHOLDER, "*", value)

    @classmethod
    def render_preset_label_details(cls, values: DetectedDiscoveryPresetValues) -> str:
        return gettext("%(format)s; %(base)s") % {
            "format": cls.render_preset_file_format_label(values),
            "base": cls.render_preset_base_file_label(values),
        }

    @classmethod
    def get_builtin_ui_presets(cls) -> list[BuiltinDiscoveryUIPreset]:
        return [
            cls.render_builtin_ui_preset(
                cls.PRESET_FOLDER_PER_LANGUAGE,
                gettext("One folder per language"),
                gettext("Matches files like cs/application.po."),
            ),
            cls.render_builtin_ui_preset(
                cls.PRESET_GETTEXT_LOCALES,
                gettext("Gettext locales layout"),
                gettext("Matches files like locale/cs/LC_MESSAGES/application.po."),
            ),
            cls.render_builtin_ui_preset(
                cls.PRESET_COMPLEX_FILENAMES,
                gettext("Complex filenames"),
                gettext("Matches files like src/locale/application.cs.po."),
            ),
            cls.render_builtin_ui_preset(
                cls.PRESET_FILENAME_LANGUAGE,
                gettext("Filename-based language variants"),
                gettext("Matches files like news_en.md."),
            ),
            cls.render_builtin_ui_preset(
                cls.PRESET_REPEATED_LANGUAGE,
                gettext("Repeated language code"),
                gettext("Matches files like locale/cs/application/cs.po."),
            ),
            cls.render_builtin_ui_preset(
                cls.PRESET_SPLIT_ANDROID,
                gettext("Split Android strings"),
                gettext("Matches files like res/values-cs/strings-about.xml."),
            ),
            cls.render_builtin_ui_preset(
                cls.PRESET_MULTIPLE_PATHS,
                gettext("Matching multiple paths"),
                gettext(
                    "Matches nested Java properties layouts and also fills the component name template."
                ),
            ),
        ]

    @classmethod
    def get_preset_values_key(
        cls, values: DetectedDiscoveryPresetValues
    ) -> tuple[str, ...]:
        return get_detected_discovery_preset_values_key(values)

    def render_detected_ui_preset(
        self, preset: DetectedDiscoveryPreset, index: int
    ) -> dict[str, object]:
        if source_count := preset.get("source_count"):
            sample = ngettext(
                "%(count)s detected source file",
                "%(count)s detected source files",
                source_count,
            ) % {"count": source_count}
            examples = preset["examples"]
            description = (
                gettext("Also matches new source files with this layout.")
                if preset.get("reusable")
                else gettext("Matches the source files found during detection.")
            )
        else:
            sample = self.render_detected_ui_examples(preset)[0]
            examples = ()
            description = ""
        values = preset["values"]
        if values.get("discovery_method") == "format":
            count = preset["source_count"]
            sample = (
                ngettext("%d detected component", "%d detected components", count)
                % count
            )
            description = gettext(
                "Automatically discover new components of this file format."
            )
        elif exclusions := values.get("exclude"):
            count = len(exclusions.splitlines())
            description += (
                " " + ngettext("%d excluded path", "%d excluded paths", count) % count
            )
        file_format_label = self.render_preset_file_format_label(values)
        base_file_label = self.render_preset_base_file_label(values)
        details = self.render_preset_label_details(values)
        return {
            "id": f"{self.DETECTED_PRESET_ID_PREFIX}{index}",
            "kind": "detected",
            "title": sample,
            "details": details,
            "file_format_label": file_format_label,
            "base_file_label": base_file_label,
            "examples": examples,
            "label": gettext("Detected: %(pattern)s [%(details)s]")
            % {
                "pattern": sample,
                "details": details,
            },
            "description": description,
            "values": values,
        }

    @staticmethod
    def render_detected_ui_example(example: str, match: regex.Pattern) -> str:
        detected = regex_match(match, example)
        if detected is None or "component" not in detected.re.groupindex:
            return example

        start, end = detected.span("component")
        if start < 0 or end < 0:
            return example
        return f"{example[:start]}*{example[end:]}"

    @classmethod
    def render_detected_ui_examples(
        cls, preset: DetectedDiscoveryPreset
    ) -> tuple[str, ...]:
        # Detected presets contain escaped literals and fixed capture groups.
        match = compile_generated_regex(f"^{preset['values']['match']}$")
        rendered: list[str] = []
        seen: set[str] = set()
        for example in preset["examples"]:
            rendered_example = cls.render_detected_ui_example(example, match)
            if rendered_example in seen:
                continue
            seen.add(rendered_example)
            rendered.append(rendered_example)
        return tuple(rendered) or preset["examples"]

    @cached_property
    def detected_discovery_presets(self) -> DetectedDiscoveryPresets:
        component = self._addon.instance.component
        if component is None or self._addon.instance.pk is not None:
            return DetectedDiscoveryPresets()
        return get_component_detected_discovery_presets(component)

    @cached_property
    def detected_ui_presets(self) -> list[dict[str, object]]:
        builtins = {
            self.get_preset_values_key(values) for values in self.PRESETS.values()
        }
        detected: list[dict[str, object]] = []
        seen: set[tuple[str, ...]] = set()
        for preset in self.detected_discovery_presets.presets:
            key = self.get_preset_values_key(preset["values"])
            if key in builtins or key in seen:
                continue
            seen.add(key)
            detected.append(self.render_detected_ui_preset(preset, len(detected) + 1))
        return detected

    @cached_property
    def generic_ui_presets(self) -> list[BuiltinDiscoveryUIPreset]:
        if self._addon.instance.pk is not None:
            return []
        return self.get_builtin_ui_presets()

    @cached_property
    def guided_presets(
        self,
    ) -> list[dict[str, object] | BuiltinDiscoveryUIPreset]:
        return [*self.detected_ui_presets, *self.generic_ui_presets]

    @cached_property
    def guided_preset_sections(self) -> list[dict[str, object]]:
        sections: list[dict[str, object]] = []
        has_detected = bool(self.detected_ui_presets)
        if has_detected:
            sections.append(
                {
                    "id": "detected",
                    "title": gettext("Detected from repository"),
                    "kind": "detected",
                    "expanded": True,
                    "presets": self.detected_ui_presets,
                }
            )
        if self.generic_ui_presets:
            sections.append(
                {
                    "id": "generic",
                    "title": gettext("Generic presets"),
                    "kind": "generic",
                    "expanded": not has_detected,
                    "presets": self.generic_ui_presets,
                }
            )
        return sections

    def get_ui_presets(
        self,
    ) -> list[dict[str, object] | BuiltinDiscoveryUIPreset]:
        return self.guided_presets

    @cached_property
    def discovery(self):
        component = self._addon.instance.component
        if component is None:
            msg = "Discovery add-on requires a component"
            raise ValueError(msg)
        discovery = ComponentDiscovery(
            component,
            **ComponentDiscovery.extract_kwargs(self.cleaned_data),
        )
        if self.by_format:
            discovery.format_results = self.detected_discovery_presets.format_results
        return discovery

    def clean(self) -> None:
        if not self.by_format and (file_format := self.cleaned_data.get("file_format")):
            is_monolingual = FILE_FORMATS[file_format].monolingual
            if is_monolingual and not self.cleaned_data.get("base_file_template"):
                raise forms.ValidationError(
                    {
                        "base_file_template": gettext(
                            "You can not use a monolingual translation without a base file."
                        )
                    }
                )
            if is_monolingual is False and self.cleaned_data["base_file_template"]:
                raise forms.ValidationError(
                    {
                        "base_file_template": gettext(
                            "You can not use a base file for bilingual translation."
                        )
                    }
                )
            if filemask_template := self.cleaned_data.get("filemask_template"):
                new_base_template = self.cleaned_data.get("new_base_template")
                base_file_template = self.cleaned_data.get("base_file_template")
                errors: dict[str, str] = {}
                if is_monolingual is False and not new_base_template:
                    errors["new_base_template"] = gettext(
                        "Define the base file for new translations when creating components from a template."
                    )
                elif is_monolingual is None and not (
                    base_file_template or new_base_template
                ):
                    errors["base_file_template"] = gettext(
                        "Define a monolingual base or new base filename when creating components from a template."
                    )
                if "*" not in filemask_template:
                    errors["filemask_template"] = gettext(
                        "The file mask must include a language wildcard (*)."
                    )

                if errors:
                    raise forms.ValidationError(errors)

        self.cleaned_data["preview"] = False

        # There are some other errors or the form was loaded from db
        if self.errors or not isinstance(self.data, QueryDict):
            return

        self.cleaned_data["preview"] = True
        if not self.cleaned_data["confirm"]:
            raise forms.ValidationError(
                gettext("Please review and confirm the matched components.")
            )

    def clean_discovery_method(self):
        return self.cleaned_data["discovery_method"] or "regex"

    def clean_match(self):
        if self.by_format:
            return ""
        match = self.cleaned_data["match"]
        if self.create_from_template:
            validate_re(match, ("component",))
            if "language" in compile_regex(match).groupindex:
                raise forms.ValidationError(
                    gettext(
                        "Omit the language named group when creating components "
                        "from a monolingual base or new base file."
                    )
                )
        else:
            validate_re(match, ("component", "language"))
        return match

    @property
    def create_from_template(self) -> bool:
        if "filemask_template" in self.cleaned_data:
            return bool(self.cleaned_data["filemask_template"])
        # match is declared before filemask_template, so fall back to raw data
        # while field-level cleaning is still in progress.
        data = getattr(self, "data", None)
        if data is None:
            return False
        value = data.get("filemask_template")
        if value is None:
            return False
        return bool(str(value).strip())

    @cached_property
    def cleaned_match_re(self):
        if "match" not in self.cleaned_data:
            return None
        try:
            return compile_regex(self.cleaned_data["match"])
        except regex.error:
            return None

    def test_render(self, value):
        if self.cleaned_match_re is None:
            matches = {"component": "test"}
        else:
            matches = dict.fromkeys(self.cleaned_match_re.groupindex, "test")
        return validate_render(value, **matches)

    def template_clean(self, name):
        value = self.cleaned_data[name]
        if not value:
            return value

        self.test_render(value)
        if not self.template_depends_on_component(value):
            raise forms.ValidationError(self.get_component_template_error())
        return value

    def template_depends_on_component(self, value: str) -> bool:
        if self.cleaned_match_re is None:
            matches = {"component": "", "language": "test"}
        else:
            matches = dict.fromkeys(self.cleaned_match_re.groupindex, "test")
        rendered = set()
        for component in self.COMPONENT_TEMPLATE_SENTINELS:
            matches["component"] = component
            rendered.add(validate_render(value, **matches))
            if len(rendered) > 1:
                return True
        return False

    def get_component_template_error(self) -> str:
        if (
            self.cleaned_match_re is not None
            and "component" in self.cleaned_match_re.groupindex
        ):
            return gettext("This template must include {{ component }}.")
        return gettext("This template must include component markup.")

    def clean_name_template(self):
        if self.by_format:
            value = self.cleaned_data["name_template"]
            validate_render(
                value,
                component="test",
                filename="test.xml",
                stem="test",
                directory="dir",
                path="dir/test.xml",
            )
            return value
        return self.template_clean("name_template")

    def clean_base_file_template(self):
        return self.template_clean("base_file_template")

    def clean_new_base_template(self):
        return self.template_clean("new_base_template")

    def clean_intermediate_template(self):
        return self.template_clean("intermediate_template")

    def clean_filemask_template(self):
        return self.template_clean("filemask_template")


class AutoAddonForm(
    BaseAddonForm["AutoTranslateAddonStoredConfiguration", "AutoTranslateAddon"],
    AutoForm,
):
    public_configuration_fields = frozenset(
        {"auto_source", "engines", "mode", "q", "threshold"}
    )

    def __init__(
        self,
        user: User | None,
        addon: AutoTranslateAddon,
        instance=None,
        **kwargs,
    ) -> None:
        BaseAddonForm.__init__(self, user, addon, **kwargs)
        if addon.documentation_build:
            # Documentation needs declared fields, not database-backed choices.
            return
        obj = addon.instance.component or addon.instance.project
        if obj is None and addon.instance.category is not None:
            obj = addon.instance.category.project
        AutoForm.__init__(
            self,
            obj=obj,
            # Add-on configuration is a durable administrative capability. Its
            # source scope is not delegated from the configuring user's direct
            # component visibility and continues to work after permission changes.
            user=None,
            **kwargs,
        )
        # Add-ons use management permissions, not the configuring user's review
        # permission. AutoTranslate applies each target's effective review settings
        # and falls back to translated when reviews are disabled.
        self.fields["mode"].choices = self.base_fields["mode"].choices

    def serialize_form(self) -> AutoTranslateAddonStoredConfiguration:
        return {
            "mode": self.cleaned_data["mode"],
            "q": self.cleaned_data["q"],
            "auto_source": self.cleaned_data["auto_source"],
            "component": self.cleaned_data["component"],
            "engines": self.cleaned_data["engines"],
            "threshold": self.cleaned_data["threshold"],
        }


class BulkEditAddonForm(BaseAddonForm, BulkEditForm):
    public_configuration_fields = frozenset(
        {
            "add_flags",
            "add_translation_flags",
            "add_labels",
            "path",
            "q",
            "remove_flags",
            "remove_translation_flags",
            "remove_labels",
            "state",
            "search",
            "replacement",
            "search_type",
        }
    )

    def __init__(self, user: User | None, addon, instance=None, **kwargs) -> None:
        BaseAddonForm.__init__(self, user, addon)
        if addon.documentation_build:
            # Keep state choices, but avoid fetching project labels.
            kwargs["labels"] = self.fields["add_labels"].queryset
        obj: Project | Component | None = None
        project: Project | None = None
        if addon.instance.component:
            obj = addon.instance.component
            project = addon.instance.component.project
        elif addon.instance.project:
            obj = project = addon.instance.project
        BulkEditForm.__init__(
            self,
            obj=obj,
            project=project,
            user=None,
            **kwargs,
        )

    def serialize_form(self):
        result = dict(self.cleaned_data)
        # Need to convert to JSON serializable objects
        result["add_labels"] = list(result["add_labels"].values_list("name", flat=True))
        result["remove_labels"] = list(
            result["remove_labels"].values_list("name", flat=True)
        )
        return result


class CDNJSForm(BaseAddonForm[dict[str, object], "CDNJSAddon"]):
    public_configuration_fields = frozenset(
        {"cookie_name", "css_selector", "threshold"}
    )

    threshold = forms.IntegerField(
        label=gettext_lazy("Translation threshold"),
        initial=0,
        max_value=100,
        min_value=0,
        required=True,
        help_text=gettext_lazy(
            "The percentage of translated strings that must be present for translation to be included."
        ),
    )
    css_selector = forms.CharField(
        label=gettext_lazy("CSS selector"),
        required=True,
        initial=".l10n",
        help_text=gettext_lazy("CSS selector to detect localizable elements."),
    )
    cookie_name = forms.CharField(
        label=gettext_lazy("Language cookie name"),
        required=False,
        initial="",
        help_text=gettext_lazy("Name of cookie which stores language preference."),
    )
    # This shadows files from the Form class
    files = forms.CharField(  # type: ignore[assignment]
        widget=forms.Textarea(),
        label=gettext_lazy("Extract strings from HTML files"),
        required=False,
        help_text=gettext_lazy(
            "List of filenames in current repository or remote URLs to parse "
            "for translatable strings."
        ),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            Field("threshold"),
            Field("css_selector"),
            Field("cookie_name"),
            Field("files"),
        )

    def clean_css_selector(self):
        try:
            CSSSelector(self.cleaned_data["css_selector"], translator="html")
        except Exception as error:
            raise forms.ValidationError(
                gettext("Could not parse CSS selector: %s") % error
            ) from error
        return self.cleaned_data["css_selector"]

    def clean_files(self):
        files = self.cleaned_data["files"]
        errors: list[str] = []

        for filename in files.splitlines():
            filename = filename.strip()
            if not filename:
                continue
            try:
                if is_remote_cdn_source(filename):
                    validate_restricted_asset_url(filename)
                else:
                    validate_filename(filename)
            except forms.ValidationError as error:
                errors.extend(error.messages)

        if errors:
            raise forms.ValidationError(errors)

        return files


class TranslationLanguageChoiceField(CachedModelChoiceField):
    def label_from_instance(self, obj):
        return str(obj.language)


class PseudolocaleAddonForm(BaseAddonForm):
    public_configuration_fields = frozenset(
        {
            "include_readonly",
            "prefix",
            "source",
            "suffix",
            "target",
            "var_multiplier",
            "var_prefix",
            "var_suffix",
        }
    )

    source = TranslationLanguageChoiceField(
        label=gettext_lazy("Source strings"),
        required=True,
        queryset=Translation.objects.none(),
    )
    target = TranslationLanguageChoiceField(
        label=gettext_lazy("Target translation"),
        required=True,
        help_text=gettext_lazy("All strings in this translation will be overwritten"),
        queryset=Translation.objects.none(),
    )
    # This shadows prefix from the Form class
    prefix = forms.CharField(  # type: ignore[assignment]
        label=gettext_lazy("Prepended static text"),
        required=False,
        initial="",
    )
    var_prefix = forms.CharField(
        label=gettext_lazy("Prepended variable text"),
        required=False,
        initial="",
    )
    suffix = forms.CharField(
        label=gettext_lazy("Appended static text"),
        required=False,
        initial="",
    )
    var_suffix = forms.CharField(
        label=gettext_lazy("Appended variable text"),
        required=False,
        initial="",
    )
    var_multiplier = forms.FloatField(
        label=gettext_lazy("Variable text multiplier"),
        required=False,
        initial=0.1,
        help_text=gettext_lazy(
            "How many times to repeat the variable text depending on "
            "the length of the source string."
        ),
    )
    include_readonly = forms.BooleanField(
        label=gettext_lazy("Include read-only strings"),
        required=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if self._addon.instance.component:
            queryset = self._addon.instance.component.translation_set.all()
            self.fields["source"].queryset = queryset  # type: ignore[attr-defined]
            self.fields["target"].queryset = queryset  # type: ignore[attr-defined]
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            *(group.as_fieldset(self) for group in self.get_field_groups()),
            ContextDiv(template="addons/pseudolocale.html"),
        )

    def get_field_groups(self) -> list[FormFieldGroup]:
        return [
            FormFieldGroup(
                gettext_lazy("Source and target"),
                ("source", "include_readonly", "target"),
            ),
            FormFieldGroup(gettext_lazy("Prepended text"), ("prefix", "var_prefix")),
            FormFieldGroup(gettext_lazy("Appended text"), ("suffix", "var_suffix")),
            FormFieldGroup(gettext_lazy("Text expansion"), ("var_multiplier",)),
        ]

    def clean(self) -> None:
        stored = self._addon.instance.configuration
        for field in ("var_prefix", "var_suffix"):
            value = self.cleaned_data.get(field)
            if (
                value is not None
                and value != stored.get(field, "")
                and len(value) > 100
            ):
                self.add_error(
                    field, gettext("Ensure this value has at most 100 characters.")
                )
        multiplier = self.cleaned_data.get("var_multiplier")
        if (
            multiplier is not None
            and multiplier != stored.get("var_multiplier", 0.1)
            and not 0 <= multiplier <= 10
        ):
            self.add_error(
                "var_multiplier", gettext("Ensure this value is between 0 and 10.")
            )
        if "source" not in self.cleaned_data or "target" not in self.cleaned_data:
            return
        if self.cleaned_data["source"] == self.cleaned_data["target"]:
            raise forms.ValidationError(
                gettext("The source and target have to be different languages.")
            )

    def serialize_form(self):
        result = dict(self.cleaned_data)
        # Need to convert to JSON serializable objects
        result["source"] = result["source"].pk
        result["target"] = result["target"].pk
        return result


class PropertiesSortAddonForm(
    BaseAddonForm[
        "PropertiesSortAddonStoredConfiguration",
        "PropertiesSortAddon",
    ]
):
    public_configuration_fields = frozenset({"case_sensitive"})

    case_sensitive = forms.BooleanField(
        label=gettext_lazy("Enable case-sensitive key sorting"),
        required=False,
        initial=False,
    )

    def serialize_form(self) -> PropertiesSortAddonStoredConfiguration:
        return {"case_sensitive": self.cleaned_data["case_sensitive"]}


class ChangeBaseAddonForm(BaseAddonForm):
    """Base form for Change-based addons."""

    public_configuration_fields = frozenset({"event_filter", "events"})

    event_filter = forms.ChoiceField(
        label=gettext_lazy("Change events to trigger"),
        required=True,
        initial=CHANGE_EVENT_FILTER_CONTENT,
        choices=(
            (
                CHANGE_EVENT_FILTER_CONTENT,
                gettext_lazy("Translation content events"),
            ),
            (
                CHANGE_EVENT_FILTER_ALL,
                gettext_lazy("All change events"),
            ),
            (
                CHANGE_EVENT_FILTER_CUSTOM,
                gettext_lazy("Selected change events"),
            ),
        ),
        help_text=gettext_lazy(
            "Choose which change events should trigger this add-on."
        ),
        widget=forms.RadioSelect(
            attrs={
                "data-addon-event-filter": "1",
                "data-addon-custom-events-value": CHANGE_EVENT_FILTER_CUSTOM,
            }
        ),
    )
    events = forms.MultipleChoiceField(
        label=gettext_lazy("Selected change events"),
        required=False,
        widget=SortedSelectMultiple(attrs={"data-addon-events": "1"}),
        choices=ActionEvents.choices,
    )

    @staticmethod
    def _data_has_events(data) -> bool:
        if hasattr(data, "getlist"):
            return bool(data.getlist("events"))
        value = data.get("events")
        if isinstance(value, (list, tuple, set)):
            return bool(value)
        return bool(value)

    @classmethod
    def _ensure_event_filter_data(cls, data, event_filter: str):
        if data is None or "event_filter" in data:
            return data
        if cls._data_has_events(data):
            event_filter = CHANGE_EVENT_FILTER_CUSTOM
        if hasattr(data, "copy"):
            data = data.copy()
        if hasattr(data, "setlist"):
            data.setlist("event_filter", [event_filter])
        else:
            data["event_filter"] = event_filter
        return data

    def __init__(self, user, addon, instance=None, *args, **kwargs) -> None:
        event_filter = get_change_event_filter(addon.instance.configuration)
        data = self._ensure_event_filter_data(kwargs.get("data"), event_filter)
        if data is not None:
            kwargs["data"] = data
        super().__init__(user, addon, instance, *args, **kwargs)
        self.fields["events"].initial = addon.instance.configuration.get("events") or []
        if self.get_event_filter() != CHANGE_EVENT_FILTER_CUSTOM:
            self.fields["events"].disabled = True

    def get_event_filter(self) -> str:
        if self.is_bound:
            return str(
                self.fields["event_filter"].widget.value_from_datadict(
                    self.data, self.files, self.add_prefix("event_filter")
                )
            )
        return get_change_event_filter(self._addon.instance.configuration)

    def serialize_form(self):
        result = dict(super().serialize_form())
        if result["event_filter"] != CHANGE_EVENT_FILTER_CUSTOM and not result.get(
            "events"
        ):
            result["events"] = self._addon.instance.configuration.get("events") or []
        return result


class BaseWebhooksAddonForm(ChangeBaseAddonForm):
    """Form for webhook add-on configuration."""

    webhook_url = WeblateServiceURLField(
        label=gettext_lazy("Webhook URL"),
        required=True,
    )

    field_order = [  # ruff: ignore[mutable-class-default]
        "webhook_url",
        "event_filter",
        "events",
    ]

    def clean_webhook_url(self) -> str:
        value = self.cleaned_data["webhook_url"]
        validate_webhook_url(value)
        return value


class WebhooksAddonForm(BaseWebhooksAddonForm):
    """Form for webhook add-on configuration."""

    secret = forms.CharField(
        label=gettext_lazy("Webhook secret"),
        validators=[
            validate_webhook_secret_string,
        ],
        required=False,
        help_text=gettext_lazy(
            "The Standard Webhooks secret is a base64 encoded string."
        ),
    )

    field_order = [  # ruff: ignore[mutable-class-default]
        "webhook_url",
        "secret",
        "event_filter",
        "events",
    ]


class FedoraMessagingAddonForm(ChangeBaseAddonForm):
    public_configuration_fields = ChangeBaseAddonForm.public_configuration_fields | {
        "connection_attempts",
        "connection_timeout",
        "publish_timeout",
        "retry_delay",
        "topic_prefix",
    }

    amqp_url = forms.CharField(
        label=gettext_lazy("AMQP broker URL"),
        help_text=gettext_lazy("The AMQP broker URL to connect to."),
        validators=[validate_fedora_messaging_url],
    )
    topic_prefix = forms.CharField(
        label=gettext_lazy("Topic prefix"),
        help_text=gettext_lazy(
            "Optional prefix to prepend to generated message topics."
        ),
        required=False,
    )
    ca_cert = forms.CharField(
        widget=forms.Textarea(),
        label=gettext_lazy("CA certificate bundle (PEM)"),
        help_text=gettext_lazy(
            'Paste only PEM certificate blocks, each starting with "-----BEGIN CERTIFICATE-----" and ending with "-----END CERTIFICATE-----".'
        ),
        required=False,
    )
    client_key = forms.CharField(
        widget=forms.Textarea(),
        label=gettext_lazy("Client private key (PEM)"),
        help_text=gettext_lazy(
            "Paste a single unencrypted PEM private key block. Encrypted private keys are not supported."
        ),
        required=False,
    )

    client_cert = forms.CharField(
        widget=forms.Textarea(),
        label=gettext_lazy("Client certificate (PEM)"),
        help_text=gettext_lazy(
            'Paste only the PEM certificate block starting with "-----BEGIN CERTIFICATE-----"; do not paste the output from "openssl x509 -text".'
        ),
        required=False,
    )
    connection_timeout = forms.IntegerField(
        label=gettext_lazy("Connection timeout"),
        help_text=gettext_lazy(
            "How many seconds to allow for connection and channel setup per attempt."
        ),
        initial=DEFAULT_FEDORA_MESSAGING_CONNECTION_TIMEOUT,
        min_value=1,
        max_value=60,
        required=False,
    )
    publish_timeout = forms.IntegerField(
        label=gettext_lazy("Publish timeout"),
        help_text=gettext_lazy(
            "How many seconds to allow for sending and the broker delivery acknowledgement per attempt, after connection setup."
        ),
        initial=DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
        min_value=1,
        max_value=60,
        required=False,
    )
    connection_attempts = forms.IntegerField(
        label=gettext_lazy("Connection attempts"),
        help_text=gettext_lazy("How many times to try connecting to the broker."),
        initial=DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
        min_value=1,
        max_value=10,
        required=False,
    )
    retry_delay = forms.IntegerField(
        label=gettext_lazy("Retry delay"),
        help_text=gettext_lazy("How many seconds to wait between connection attempts."),
        initial=DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
        min_value=0,
        max_value=60,
        required=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            *(group.as_fieldset(self) for group in self.get_field_groups())
        )

    def get_field_groups(self) -> list[FormFieldGroup]:
        return [
            FormFieldGroup(
                gettext_lazy("Broker connection"), ("amqp_url", "topic_prefix")
            ),
            FormFieldGroup(
                gettext_lazy("Timeouts and retries"),
                (
                    "connection_timeout",
                    "publish_timeout",
                    "connection_attempts",
                    "retry_delay",
                ),
            ),
            FormFieldGroup(
                gettext_lazy("TLS credentials"),
                ("ca_cert", "client_key", "client_cert"),
            ),
            FormFieldGroup(gettext_lazy("Event selection"), ("event_filter", "events")),
        ]

    def serialize_form(self):
        # ruff: ignore[import-outside-top-level]
        from .fedora_messaging import FedoraMessagingAddon

        result = dict(super().serialize_form())
        result["topic_prefix"] = FedoraMessagingAddon.normalize_topic_prefix(
            result.get("topic_prefix")
        )
        if result.get("publish_timeout") is None:
            result["publish_timeout"] = DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT
        if result.get("connection_timeout") is None:
            result["connection_timeout"] = DEFAULT_FEDORA_MESSAGING_CONNECTION_TIMEOUT
        if result.get("connection_attempts") is None:
            result["connection_attempts"] = DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS
        if result.get("retry_delay") is None:
            result["retry_delay"] = DEFAULT_FEDORA_MESSAGING_RETRY_DELAY
        return result

    def clean_topic_prefix(self) -> str:
        # ruff: ignore[import-outside-top-level]
        from .fedora_messaging import TOPIC_PREFIX_MAX_LENGTH, FedoraMessagingAddon

        result = FedoraMessagingAddon.normalize_topic_prefix(
            self.cleaned_data["topic_prefix"]
        )
        if not result.isascii():
            raise forms.ValidationError(
                gettext("Topic prefix can contain only ASCII characters."),
                code="invalid",
            )
        if len(result) > TOPIC_PREFIX_MAX_LENGTH:
            raise forms.ValidationError(
                gettext("Topic prefix must not exceed %(limit)d characters."),
                code="max_length",
                params={"limit": TOPIC_PREFIX_MAX_LENGTH},
            )
        return result

    def clean(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from .fedora_messaging import (
            FedoraMessagingAddon,
            FedoraMessagingConfigurationError,
        )

        amqp_url = self.cleaned_data.get("amqp_url")
        retry_delay = self.cleaned_data.get("retry_delay")
        connection_attempts = (
            self.cleaned_data.get("connection_attempts")
            or DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS
        )
        if retry_delay is None:
            retry_delay = DEFAULT_FEDORA_MESSAGING_RETRY_DELAY

        if amqp_url:
            if urlparse(amqp_url).scheme == "amqps":
                if (
                    not self.cleaned_data.get("ca_cert")
                    or not self.cleaned_data.get("client_key")
                    or not self.cleaned_data.get("client_cert")
                ):
                    raise forms.ValidationError(
                        {
                            "amqp_url": gettext(
                                "The SSL certificates have to be provided for SSL connection."
                            )
                        }
                    )

            elif (
                self.cleaned_data.get("ca_cert")
                or self.cleaned_data.get("client_key")
                or self.cleaned_data.get("client_cert")
            ):
                raise forms.ValidationError(
                    {
                        "amqp_url": gettext(
                            "The SSL certificates are not used without a SSL connection."
                        )
                    }
                )

        if amqp_url:
            try:
                FedoraMessagingAddon.configure_fedora_messaging(
                    amqp_url=amqp_url,
                    ca_cert=self.cleaned_data.get("ca_cert"),
                    client_key=self.cleaned_data.get("client_key"),
                    client_cert=self.cleaned_data.get("client_cert"),
                    connection_attempts=connection_attempts,
                    retry_delay=retry_delay,
                    force_update=True,
                )
                FedoraMessagingAddon.validate_broker_tls(amqp_url)
            except FedoraMessagingConfigurationError as error:
                raise forms.ValidationError(error.message) from error
