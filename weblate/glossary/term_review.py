# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from weblate.checks.flags import Flags
from weblate.trans.util import join_plural, split_plural
from weblate.trans.validators import validate_new_text_length

if TYPE_CHECKING:
    from weblate.auth.models import User
    from weblate.trans.models import Translation, Unit
    from weblate.trans.models.unit import UnitQuerySet


def can_propose_term(user: User, translation: Translation) -> bool:
    # ruff: ignore[import-outside-top-level]
    from weblate.auth.permissions import check_permission
    from weblate.trans.models.agreement import ContributorAgreement  # ruff: ignore[import-outside-top-level]
    from weblate.trans.models.translation import normalize_translation_check_flags  # ruff: ignore[import-outside-top-level]

    component = translation.component
    if not (
        user.is_authenticated
        and user.email
        and user.can_access_component(component)
        and component.is_glossary
        and component.glossary_term_review
        and component.manage_units
        and component.file_format_cls.can_add_unit
        and (not component.has_template() or component.edit_template)
        and not component.locked
        and component.project.paid
    ):
        return False

    if not translation.is_source:
        return bool(user.has_perm("suggestion.add", translation))

    # Bilingual source translations are read-only for translation editing.
    flags = translation.check_flags
    if translation.source_editing_disabled:
        flags = normalize_translation_check_flags(flags, needs_readonly=False)
    return (
        "read-only" not in Flags(component.all_flags, flags)
        and translation.enable_suggestions
        and check_permission(
            user, "suggestion.add", translation, allow_limited_without_language=True
        )
        and (
            user.is_bot
            or not component.effective_agreement
            or ContributorAgreement.objects.has_agreed(user, component)
        )
    )


def can_review_terms(user: User, translation: Translation) -> bool:
    component = translation.component
    return bool(
        user.can_access_component(component)
        and component.is_glossary
        and component.glossary_term_review
        and user.has_perms(
            ["unit.add", "glossary.terminology"], component.source_translation
        )
    )


def matching_glossary_sources(
    translation: Translation, source: str | list[str]
) -> UnitQuerySet:
    if isinstance(source, list):
        source = join_plural(source)
    return translation.component.source_translation.unit_set.filter(
        source=source
    ).order_by("context", "pk")


@dataclass(frozen=True)
class GlossaryTermMatch:
    source: Unit
    translation: Unit | None


def get_glossary_matches(
    translation: Translation, source: str | list[str]
) -> list[GlossaryTermMatch]:
    matches = list(matching_glossary_sources(translation, source))
    if translation.is_source:
        return [GlossaryTermMatch(unit, unit) for unit in matches]
    targets = {
        unit.source_unit_id: unit
        for unit in translation.unit_set.filter(source_unit__in=matches)
    }
    return [GlossaryTermMatch(unit, targets.get(unit.pk)) for unit in matches]


def validate_glossary_addition(
    translation: Translation,
    source: str,
    context: str,
    explanation: str,
    *,
    another_meaning: bool,
    existing_source: int | None = None,
) -> None:
    matches = matching_glossary_sources(translation, source)
    identity = translation.get_new_unit_id_hash(source, context)
    if existing_source is not None:
        if (
            translation.is_source
            or translation.component.has_template()
            or not matches.filter(pk=existing_source, id_hash=identity).exists()
        ):
            raise ValidationError(gettext("Select an existing term in this glossary."))
        return
    if not matches.exists():
        return
    if (
        another_meaning
        and context.strip()
        and explanation.strip()
        and not matches.filter(context=context).exists()
    ):
        return
    raise ValidationError(
        gettext(
            "This term already exists. Use an existing entry or provide a different "
            "context and an explanation for another meaning."
        ),
        code="glossary_term_exists",
    )


def validate_proposed_term(
    translation: Translation,
    source: str,
    context: str,
    explanation: str,
    target: str,
    *,
    another_meaning: bool,
) -> None:
    origin = translation.component.source_translation
    if origin.component.has_template() and not context:
        raise ValidationError(gettext("A translation key is required."))
    origin.validate_new_unit_text_length(context, source, None, explanation)
    validate_new_text_length(target)
    origin.validate_new_unit_data(
        context, split_plural(source), explanation=explanation
    )
    validate_glossary_addition(
        origin, source, context, explanation, another_meaning=another_meaning
    )
