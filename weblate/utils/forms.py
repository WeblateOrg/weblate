# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from crispy_forms.layout import Div, Field, Fieldset, LayoutObject
from crispy_forms.utils import TEMPLATE_PACK, render_field
from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import ModelChoiceIterator
from django.template.loader import render_to_string
from django.utils.text import normalize_newlines
from django.utils.translation import gettext, gettext_lazy

from weblate.formats.helpers import CONTROLCHARS
from weblate.trans.defines import EMAIL_LENGTH, USERNAME_LENGTH
from weblate.trans.filter import FILTERS
from weblate.trans.util import sort_unicode
from weblate.utils.email import email_key, email_key_expression

from .validators import (
    WeblateServiceURLValidator,
    validate_bitmap,
    validate_email,
    validate_upload_size,
    validate_username,
)

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import User
    from weblate.trans.models import Project
    from weblate.workspaces.models import Workspace


@dataclass(frozen=True)
class FormFieldGroup:
    """Share a group of configuration fields between forms and documentation."""

    title: StrOrPromise
    fields: tuple[str, ...]
    description: StrOrPromise = ""

    def as_fieldset(self, form: forms.Form, *layout: LayoutObject) -> Fieldset:
        fields = list(layout) if layout else [Field(name) for name in self.fields]
        if not self.description:
            return Fieldset(self.title, *fields)
        description_id = f"{form[self.fields[0]].auto_id}_scope"
        return Fieldset(
            self.title,
            ContextDiv(
                template="snippets/form-description.html",
                context={
                    "description_id": description_id,
                    "description": self.description,
                },
            ),
            *fields,
            aria_describedby=description_id,
        )


class FieldDocsMixin(forms.Form):
    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        raise NotImplementedError


class QueryField(forms.CharField):
    def __init__(
        self,
        parser: Literal["unit", "user", "superuser", "screenshot"] = "unit",
        **kwargs,
    ) -> None:
        from weblate.utils.search import MAX_SEARCH_QUERY_LENGTH  # ruff: ignore[import-outside-top-level]

        if "label" not in kwargs:
            kwargs["label"] = gettext_lazy("Query")
        if "required" not in kwargs:
            kwargs["required"] = False
        if "widget" not in kwargs:
            kwargs["widget"] = forms.Textarea(attrs={"cols": None, "rows": 1})
        kwargs["max_length"] = MAX_SEARCH_QUERY_LENGTH
        self.parser = parser
        super().__init__(**kwargs)
        self.widget.attrs["data-lt-active"] = "false"

    def clean(self, value):
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import (
            get_anonymous,
        )
        from weblate.utils.search import (  # ruff: ignore[import-outside-top-level]
            SearchQueryError,
            parse_query,
        )

        if not value:
            if self.required:
                raise ValidationError(gettext("Missing query string."))
            return ""
        value = super().clean(value)
        try:
            # Use anonymous user for parsing here, it is needed for some searches
            # and anonymous user will serve well for the validation.
            parse_query(value, parser=self.parser, user=get_anonymous())
        except SearchQueryError as error:
            raise ValidationError(
                gettext("Could not parse query string: {}").format(error)
            ) from error
        return value


class UsernameField(forms.CharField):
    default_validators = [validate_username]  # ruff: ignore[mutable-class-default]

    def __init__(
        self,
        *,
        max_length: int | None = USERNAME_LENGTH,
        min_length: int | None = None,
        strip: bool = True,
        empty_value: str = "",
        required: bool = True,
        label: StrOrPromise | None = None,
        help_text: StrOrPromise | None = None,
        **kwargs,
    ) -> None:
        self.valid: str | None = None
        if not label:
            label = gettext_lazy("Username")
        if not help_text:
            help_text = gettext_lazy(
                "Username may only contain letters, numbers or the following characters: @ . + - _"
            )

        super().__init__(
            max_length=max_length,
            min_length=min_length,
            strip=strip,
            empty_value=empty_value,
            help_text=help_text,
            label=label,
            required=required,
            **kwargs,
        )


class UserField(forms.CharField):
    @staticmethod
    def get_email_owner(value: str) -> User:
        # An e-mail-shaped user name does not prove ownership of the address.
        from weblate.accounts.models import (  # ruff: ignore[import-outside-top-level]
            VerifiedEmail,
        )
        from weblate.auth.models import User  # ruff: ignore[import-outside-top-level]

        normalized = email_key(value)
        verified_users = (
            VerifiedEmail.objects.alias(normalized_email=email_key_expression("email"))
            .filter(normalized_email=normalized, is_deliverable=True)
            .values("social__user_id")
        )
        return (
            User.objects.alias(normalized_email=email_key_expression("email"))
            .filter(Q(normalized_email=normalized) | Q(pk__in=verified_users))
            .distinct()
            .get()
        )

    def __init__(
        self,
        queryset=None,
        empty_label="---------",
        to_field_name=None,
        limit_choices_to=None,
        blank=None,
        allow_email: bool = True,
        username_first: bool = False,
        **kwargs,
    ) -> None:
        # This swallows some parameters to mimic ModelChoiceField API
        self.allow_email = allow_email
        self.username_first = username_first
        super().__init__(**kwargs)

    def widget_attrs(self, widget):
        attrs = super().widget_attrs(widget)
        attrs["dir"] = "ltr"
        attrs["class"] = "user-autocomplete"
        attrs["spellcheck"] = "false"
        attrs["autocorrect"] = "off"
        attrs["autocomplete"] = "off"
        attrs["autocapitalize"] = "off"
        return attrs

    def clean(self, value: str | None) -> User | None:
        from weblate.auth.models import User  # ruff: ignore[import-outside-top-level]

        if not value:
            if self.required:
                raise ValidationError(gettext("Missing username or e-mail."))
            return None
        if any(char in value for char in CONTROLCHARS):
            raise ValidationError(
                gettext("String contains control character: %s") % repr(value)
            )
        if self.username_first:
            try:
                return User.objects.get(username=value)
            except User.DoesNotExist:
                pass
            except User.MultipleObjectsReturned as error:
                raise ValidationError(
                    gettext("More possible users were found.")
                ) from error
        if self.allow_email and "@" in value:
            try:
                return self.get_email_owner(value)
            except User.DoesNotExist:
                # A username can contain @ without being an e-mail owner.
                pass
            except User.MultipleObjectsReturned as error:
                raise ValidationError(
                    gettext("More possible users were found.")
                ) from error
        if not self.username_first:
            try:
                return User.objects.get(username=value)
            except User.DoesNotExist as error:
                raise ValidationError(
                    gettext("Could not find any such user.")
                ) from error
            except User.MultipleObjectsReturned as error:
                raise ValidationError(
                    gettext("More possible users were found.")
                ) from error
        raise ValidationError(gettext("Could not find any such user."))


class EmailField(forms.EmailField):
    """
    Slightly restricted EmailField.

    We block some additional local parts and customize error messages.
    """

    default_validators = [validate_email]  # ruff: ignore[mutable-class-default]

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("max_length", EMAIL_LENGTH)
        super().__init__(*args, **kwargs)


class AssetFileField(forms.FileField):
    def __init__(self, *args, **kwargs) -> None:
        validators = list(kwargs.pop("validators", ()))
        validators.insert(0, validate_upload_size)
        super().__init__(*args, validators=validators, **kwargs)


class AssetImageField(forms.ImageField):
    def to_python(self, data):
        # ImageField opens every Pillow plugin, including ICO, which can decode
        # an oversized embedded image before model validators see it.
        result = forms.FileField.to_python(self, data)
        validate_bitmap(result)
        return result


class SortedChoiceWidget(forms.widgets.ChoiceWidget):
    """Wrapper class to sort choices alphabetically."""

    def optgroups(self, name, value, attrs=None):
        groups = super().optgroups(name, value, attrs)
        # Keep the empty choice first, sorting could move it in the middle of
        # the list, making it hard to discover with searchable widgets.
        empty_groups = []
        other_groups = []
        for group in groups:
            if group[1] and not str(group[1][0]["value"]):
                empty_groups.append(group)
            else:
                other_groups.append(group)
        return empty_groups + sort_unicode(
            other_groups, lambda val: str(val[1][0]["label"])
        )


class SortedSelect(SortedChoiceWidget, forms.Select):
    """Wrapper class to sort choices alphabetically."""


class ColorWidget(forms.RadioSelect):
    def __init__(self, attrs=None, choices=()) -> None:
        attrs = {**(attrs or {}), "class": "color_edit"}
        super().__init__(attrs, choices)


class SortedSelectMultiple(SortedSelect, forms.SelectMultiple):
    """Wrapper class to sort choices alphabetically."""


class SearchableSelect(forms.Select):
    """Select widget with search on client side."""

    def __init__(self, attrs=None, choices=()) -> None:
        attrs = {**(attrs or {})}
        existing = attrs.get("class", "").split()
        if "searchable-select" not in existing:
            existing.append("searchable-select")
        attrs["class"] = " ".join(existing)
        super().__init__(attrs, choices)


class SortedSearchableSelect(SortedChoiceWidget, SearchableSelect):
    """Wrapper class to sort choices and provide client side search."""


class ContextDiv(Div):
    def __init__(self, *fields, **kwargs) -> None:
        self.context = kwargs.pop("context", {})
        super().__init__(*fields, **kwargs)

    def render(self, form, context, template_pack=TEMPLATE_PACK, **kwargs):
        template = self.get_template_name(template_pack)
        return render_to_string(template, self.context)


class InheritedSetting(LayoutObject):
    template = "%s/layout/inherited_setting.html"

    def __init__(self, field: str, inherit_field: str | None = None) -> None:
        self.field = field
        self.inherit_field = inherit_field or f"inherit_{field}"
        self.fields = [self.inherit_field, self.field]

    def render(self, form, context, template_pack=TEMPLATE_PACK, **kwargs):
        if self.inherit_field not in form.fields:
            return render_field(
                self.field, form, context, template_pack=template_pack, **kwargs
            )

        inherit_widget = form.fields[self.inherit_field].widget
        if inherit_widget.is_hidden:
            return render_field(
                self.field, form, context, template_pack=template_pack, **kwargs
            )

        template = self.get_template_name(template_pack)
        inherit_field = render_field(
            self.inherit_field,
            form,
            context,
            template_pack=template_pack,
            extra_context={"wrapper_class": "inherited-setting-checkbox"},
            **kwargs,
        )
        value_field = render_field(
            self.field,
            form,
            context,
            template_pack=template_pack,
            extra_context={"wrapper_class": "inherited-setting-value"},
            **kwargs,
        )
        return render_to_string(
            template,
            {
                "field_name": self.field,
                "inherit_field": inherit_field,
                "value_field": value_field,
            },
        )


class SearchField(Field):
    def __init__(
        self,
        *args,
        user: User | None = None,
        project: Project | None = None,
        allow_save: bool = False,
        **kwargs,
    ) -> None:
        kwargs["template"] = "snippets/query-field.html"
        super().__init__(*args, **kwargs)
        self.user = user if user is not None and user.is_authenticated else None
        self.project = project
        self.allow_save = allow_save

    def render(
        self, form, context, template_pack=TEMPLATE_PACK, extra_context=None, **kwargs
    ):
        if extra_context is not None:
            raise TypeError
        extra_context = {
            "custom_filter_list": self.get_search_query_choices(form),
            "saved_filter_lists": self.get_saved_search_choices(),
            "saved_search_project": self.project,
            "can_save_search": self.allow_save and self.user is not None,
        }
        return super().render(form, context, template_pack, extra_context, **kwargs)

    def get_saved_search_choices(
        self,
    ) -> list[tuple[StrOrPromise, list[tuple[str, str, str, str]]]]:
        """Return saved searches grouped by scope for the query dropdown."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import SavedSearch

        scope = Q()
        if self.project is not None:
            scope |= Q(project=self.project)
        if self.user is not None:
            scope |= Q(user=self.user)
        if not scope:
            return []

        project_searches: list[tuple[str, str, str, str]] = []
        user_searches: list[tuple[str, str, str, str]] = []
        for search in (
            SavedSearch.objects.filter(scope)
            .only("pk", "name", "query", "project_id")
            .order()
        ):
            entry = (f"saved-{search.pk}", search.name, search.query, "")
            if search.project_id is not None:
                project_searches.append(entry)
            else:
                user_searches.append(entry)

        return [
            (heading, entries)
            for heading, entries in (
                (gettext_lazy("Project searches"), project_searches),
                (gettext_lazy("My searches"), user_searches),
            )
            if entries
        ]

    def get_search_query_choices(self, form):
        """Return all filtering choices for query field."""
        filter_keys = [
            "nottranslated",
            "todo",
            "translated",
            "fuzzy",
            "suggestions",
            "variants",
            "screenshots",
            "labels",
            "context",
            "nosuggestions",
            "comments",
            "source_comments",
            "allchecks",
            "approved",
            "unapproved",
        ]
        if not form.fields[self.fields[0]].required:
            filter_keys.insert(0, "all")
        result = [
            (
                key,
                FILTERS.get_filter_name(key),
                FILTERS.get_filter_query(key),
                FILTERS.get_filter_color(key),
            )
            for key in sorted(filter_keys, key=FILTERS.get_filter_order)
        ]
        user: User | None = getattr(form, "user", None)
        if user is not None and user.is_authenticated:
            result.extend(
                (
                    (
                        "comments_by_me",
                        gettext_lazy("Strings with comments by me"),
                        f'comment_author:="{user.username}"',
                        "",
                    ),
                    (
                        "source_comments_by_me",
                        gettext_lazy("Strings with source comments by me"),
                        f'source_comment_author:="{user.username}"',
                        "",
                    ),
                )
            )
        return result


class CachedQueryIterator(ModelChoiceIterator):
    """
    Choice iterator for cached querysets.

    It assumes the queryset is reused and avoids using an iterator or counting queries.
    """

    def __iter__(self):
        if self.field.empty_label is not None:
            yield ("", self.field.empty_label)
        for obj in self.queryset:
            yield self.choice(obj)

    def __len__(self) -> int:
        return len(self.queryset) + (1 if self.field.empty_label is not None else 0)

    def __bool__(self) -> bool:
        return self.field.empty_label is not None or bool(self.queryset)


class WorkspaceChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj: Workspace) -> str:
        return obj.display_name


class CachedModelChoiceField(forms.ModelChoiceField):
    iterator = CachedQueryIterator

    def _get_queryset(self):
        return self._queryset

    def _set_queryset(self, queryset) -> None:
        self._queryset = queryset
        self.widget.choices = self.choices

    queryset = property(_get_queryset, _set_queryset)


class CachedModelMultipleChoiceField(
    CachedModelChoiceField, forms.ModelMultipleChoiceField
):
    pass


class WeblateServiceURLField(forms.URLField):
    default_validators = [WeblateServiceURLValidator()]  # ruff: ignore[mutable-class-default]


class NormalizedNewlineCharField(forms.CharField):
    def to_python(self, value):
        return normalize_newlines(str(super().to_python(value)))


class WeblateDateInput(forms.DateInput):
    input_type = "date"
