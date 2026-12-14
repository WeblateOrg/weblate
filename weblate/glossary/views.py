# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils.translation import gettext
from django.views.decorators.http import require_http_methods, require_POST

from weblate.glossary.forms import GlossaryTermProposalForm, TermForm
from weblate.glossary.models import (
    GlossaryTermProposal,
    get_glossary_terms,
    prepare_glossary_alternatives,
)
from weblate.glossary.term_review import (
    can_propose_term,
    can_review_terms,
    get_glossary_matches,
    validate_proposed_term,
)
from weblate.trans.exceptions import (
    SuggestionSimilarToTranslationError,
    SuggestionTooLongError,
)
from weblate.trans.models import Suggestion, Translation, Unit
from weblate.trans.models.backup import backup_author_context
from weblate.utils import messages
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.ratelimit import session_ratelimit_post
from weblate.utils.views import get_form_errors, parse_path

if TYPE_CHECKING:
    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.trans.models import Component


@require_POST
@login_required
@session_ratelimit_post("glossary")
def add_glossary_term(request: AuthenticatedHttpRequest, unit_id):
    unit = get_object_or_404(Unit, pk=int(unit_id))
    component = unit.translation.component
    user = request.user
    user.check_access_component(component)

    if not user.has_perm("glossary.add", component.project):
        return JsonResponse(
            {"responseCode": 403, "responseDetails": gettext("Permission denied.")}
        )

    form = TermForm(unit, user, request.POST)
    if not form.is_valid():
        return glossary_add_error(
            request, form, "\n".join(get_form_errors(form)), code=403
        )
    translation = form.cleaned_data["translation"]
    try:
        added = translation.add_unit(request, **form.save_kwargs())
    except WeblateLockTimeoutError:
        return glossary_add_error(
            request,
            form,
            gettext(
                "Could not add the glossary term because another background "
                "operation is in progress. Please try again later."
            ),
            code=423,
        )
    except ValidationError as error:
        return glossary_add_error(request, form, "\n".join(error.messages))
    terms = form.cleaned_data["terms"]
    if added.pk not in terms:
        terms.append(added.pk)
    all_terms = get_glossary_terms(unit, full=True)
    existing_ids = {term.pk for term in all_terms}
    if added.pk not in existing_ids:
        all_terms.append(added)
        existing_ids.add(added.pk)
    all_terms.extend(translation.unit_set.filter(pk__in=set(terms) - existing_ids))
    for term in all_terms:
        prepare_glossary_alternatives(term)
    return JsonResponse(
        {
            "responseCode": 200,
            "responseDetails": "",
            "results": render_to_string(
                "snippets/glossary.html",
                {"glossary": all_terms, "unit": unit, "user": user},
            ),
            "terms": ",".join(str(pk) for pk in terms),
        }
    )


def glossary_add_error(request, form, details, *, code=400):
    translation = form.cleaned_data.get("translation")
    source = form.cleaned_data.get("source")
    context = {"details": details}
    if translation and source:
        context.update(
            glossary_translation=translation,
            matches=get_glossary_matches(translation, source),
            can_propose=can_propose_term(request.user, translation),
        )
    return JsonResponse(
        {
            "responseCode": code,
            "responseDetails": details,
            "feedback": render_to_string(
                "glossary/term_matches.html", context, request=request
            ),
        }
    )


@login_required
@require_http_methods(["GET", "POST"])
@session_ratelimit_post("glossary")
def propose_term(request: AuthenticatedHttpRequest, path):
    translation = parse_path(request, path, (Translation,))
    user = request.user
    if not can_propose_term(user, translation):
        raise PermissionDenied

    initial = {}
    unit_id = request.GET.get("unit", "")
    if request.method == "GET" and len(unit_id) <= 10 and unit_id.isdecimal():
        unit = get_object_or_404(Unit.objects.filter_access(user), pk=int(unit_id))
        if (
            unit.translation.language_id == translation.language_id
            and translation.component in unit.translation.component.project.glossaries
            and unit.effective_source_language.pk
            == translation.component.source_language_id
        ):
            initial["source"] = unit.get_source_plurals()[0]
            if not translation.is_source:
                initial["target"] = unit.get_target_plurals()[0]

    form = GlossaryTermProposalForm(
        translation, request.POST if request.method == "POST" else None, initial=initial
    )
    matches = []
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        source = data["source"]
        context = data["context"]
        target = data.get("target", "")
        component = translation.component
        try:
            with transaction.atomic():
                component.lock.acquire_transaction()
                validate_proposed_term(
                    translation,
                    source,
                    context,
                    data["explanation"],
                    target,
                    another_meaning=data["glossary_meaning"],
                )
                _, created = GlossaryTermProposal.objects.get_or_create(
                    component=component,
                    id_hash=translation.get_new_unit_id_hash(source, context),
                    defaults={
                        "user": user,
                        "source": source,
                        "context": context,
                        "explanation": data["explanation"],
                        "target": target,
                        "target_translation": translation if target else None,
                        "another_meaning": data["glossary_meaning"],
                    },
                )
        except ValidationError as error:
            form.add_error(None, error)
            matches = get_glossary_matches(translation, source)
        except WeblateLockTimeoutError:
            form.add_error(None, gettext("The component is busy. Please try again."))
        else:
            if not created:
                form.add_error(None, gettext("This term is already awaiting review."))
            else:
                messages.success(
                    request, gettext("Glossary term submitted for review.")
                )
                return redirect(translation)
    return render(
        request,
        "glossary/term_form.html",
        {
            "form": form,
            "object": translation,
            "glossary_translation": translation,
            "matches": matches,
            "propose": True,
        },
    )


def approve_proposed_term(
    request: AuthenticatedHttpRequest,
    proposal: GlossaryTermProposal,
    *,
    source_only: bool,
) -> None:
    origin = proposal.component.source_translation
    target = proposal.target_translation
    proposer = proposal.user
    suggest = bool(proposal.target and not source_only)
    unavailable = gettext(
        "The translation can no longer be suggested. You can approve the source term alone."
    )
    if suggest and not (
        target is not None
        and target.component_id == proposal.component_id
        and not target.is_source
        and proposer is not None
        and proposer.is_active
        and proposer.can_access_component(proposal.component)
        and proposer.has_perm("suggestion.add", target)
    ):
        raise ValidationError(unavailable)
    validate_proposed_term(
        origin,
        proposal.source,
        proposal.context,
        proposal.explanation,
        "",
        another_meaning=proposal.another_meaning,
    )
    with backup_author_context(
        proposal.backup_author_claim_id,
        proposal.component.project_id,
        author_id=proposal.user_id,
    ) as claimed_author:
        source_unit = origin.add_unit(
            request,
            proposal.context,
            proposal.source,
            extra_flags="terminology",
            explanation=proposal.explanation,
            author=claimed_author or proposer,
            glossary_meaning=proposal.another_meaning,
        )
    if suggest and target is not None and proposer is not None:
        try:
            target_unit = target.unit_set.get(source_unit=source_unit)
            if not proposer.has_perm("suggestion.add", target_unit):
                raise ValidationError(unavailable)
            Suggestion.objects.add(
                target_unit, [proposal.target], None, user=proposer, actor=request.user
            )
        except (
            Unit.DoesNotExist,
            SuggestionSimilarToTranslationError,
            SuggestionTooLongError,
        ) as error:
            raise ValidationError(unavailable) from error


def resolve_term_proposal(
    request: AuthenticatedHttpRequest,
    component: Component,
    proposal_id: int,
    action: str,
) -> None:
    with transaction.atomic():
        component.lock.acquire_transaction()
        proposal = get_object_or_404(
            GlossaryTermProposal.objects.select_for_update(),
            component=component,
            pk=proposal_id,
        )
        proposal.component = component
        if action != "reject":
            approve_proposed_term(
                request, proposal, source_only=action == "approve-source"
            )
        proposal.delete()


@login_required
@require_http_methods(["GET", "POST"])
@session_ratelimit_post("glossary")
def review_terms(request: AuthenticatedHttpRequest, path):
    translation = parse_path(request, path, (Translation,))
    if not translation.is_source or not can_review_terms(request.user, translation):
        raise PermissionDenied
    component = translation.component
    proposals = GlossaryTermProposal.objects.filter(component=component)
    if request.method == "POST":
        action = request.POST.get("action")
        proposal_id = request.POST.get("proposal", "")
        if (
            action not in {"approve", "approve-source", "reject"}
            or len(proposal_id) > 10
            or not proposal_id.isdecimal()
        ):
            return HttpResponseBadRequest()
        try:
            resolve_term_proposal(request, component, int(proposal_id), action)
        except ValidationError as error:
            component.unload_sources()
            for message in error.messages:
                messages.error(request, message)
        except WeblateLockTimeoutError:
            messages.error(request, gettext("The component is busy. Please try again."))
        else:
            messages.success(
                request,
                gettext("Glossary term proposal rejected.")
                if action == "reject"
                else gettext("Glossary term approved."),
            )
        return redirect("glossary-review-terms", path=translation.get_url_path())
    return render(
        request,
        "glossary/review_terms.html",
        {
            "object": translation,
            "proposals": Paginator(
                proposals.select_related(
                    "user", "target_translation__language"
                ).order_by("timestamp", "pk"),
                50,
            ).get_page(request.GET.get("page")),
            "show_proposers": request.user.has_perm(
                "contribution.view_author", translation
            ),
        },
    )
