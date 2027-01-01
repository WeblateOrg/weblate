# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy

from weblate.trans.forms import NewBilingualGlossaryUnitForm
from weblate.trans.models import Translation, Unit

if TYPE_CHECKING:
    from django.http import QueryDict

    from weblate.auth.models import User
    from weblate.trans.models.translation import NewUnitParams, TranslationQuerySet


class CommaSeparatedIntegerField(forms.Field):
    def to_python(self, value) -> list[int]:
        if not value:
            return []

        try:
            return [int(item.strip()) for item in value.split(",") if item.strip()]
        except (ValueError, TypeError) as error:
            raise ValidationError(gettext("Invalid integer list!")) from error


class GlossaryModelChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj) -> str:
        return obj.component.name


class TermForm(NewBilingualGlossaryUnitForm, forms.ModelForm):
    """Form for adding term to a glossary."""

    terms = CommaSeparatedIntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Unit
        # ruff: ignore[mutable-class-default]
        fields = [
            "context",
            "source",
            "target",
            "translation",
            "explanation",
        ]
        # ruff: ignore[mutable-class-default]
        widgets = {
            "context": forms.TextInput,
            "source": forms.TextInput,
            "target": forms.TextInput,
            "explanation": forms.TextInput,
        }
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "translation": GlossaryModelChoiceField,
        }

    def __init__(
        self,
        unit: Unit,
        user: User,
        data: dict | None = None,
        glossaries: TranslationQuerySet | None = None,
        filter_permissions: bool = True,
    ) -> None:
        self.unit = unit
        translation = unit.translation
        if glossaries is None:
            glossaries = Translation.objects.filter(
                language=translation.language,
                component__in=translation.component.project.glossaries,
            ).prefetch()
        self.glossaries = glossaries.filter(
            component__manage_units=True,
            component__source_language=unit.effective_source_language,
        )
        if filter_permissions:
            exclude = [
                glossary.pk
                for glossary in self.glossaries
                if not user.has_perm("unit.add", glossary)
            ]
            if exclude:
                self.glossaries = self.glossaries.exclude(pk__in=exclude)

        super().__init__(
            translation=translation,
            user=user,
            data=data,
            auto_id="id_add_term_%s",
        )

    def patch_fields(self) -> None:
        super().patch_fields()
        self.patch_glossary_fields()
        cast(
            "GlossaryModelChoiceField", self.fields["translation"]
        ).queryset = self.glossaries
        self.fields["translation"].label = gettext("Glossary")
        if len(self.glossaries) == 1:
            self.fields["translation"].initial = self.glossaries[0]

        if self.unit.is_source and len(self.glossaries) == 1:
            self.fields["terminology"].initial = self.user.has_perm(
                "glossary.terminology", self.glossaries[0]
            )

        if self.unit.translation.is_source:
            self.fields["target"] = forms.CharField(
                required=False, widget=forms.HiddenInput()
            )

    def clean(self) -> None:
        self.translation = cast("Translation", self.cleaned_data.get("translation"))
        # Validate fields only if translation is valid
        if self.translation:
            super().clean()

    def as_kwargs(self) -> NewUnitParams:
        result = super().as_kwargs()
        if self.cleaned_data["translation"].is_source:
            result["target"] = None
        result["skip_existing"] = bool(self.cleaned_data.get("terminology"))
        return result


class GlossaryTermProposalForm(forms.Form):
    source = forms.CharField(label=gettext_lazy("Source term"))
    context = forms.CharField(label=gettext_lazy("Context"), required=False)
    explanation = forms.CharField(
        label=gettext_lazy("Explanation"), widget=forms.Textarea, required=False
    )
    target = forms.CharField(
        label=gettext_lazy("Suggested translation"), required=False
    )
    glossary_meaning = forms.BooleanField(widget=forms.HiddenInput, required=False)

    def __init__(
        self,
        translation: Translation,
        data: QueryDict | None = None,
        *,
        initial: dict[str, str] | None = None,
    ) -> None:
        super().__init__(data=data, initial=initial)
        self.fields["context"].label = translation.component.context_label
        self.fields["context"].required = translation.component.has_template()
        if translation.is_source:
            del self.fields["target"]
