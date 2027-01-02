# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from collections import Counter
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html import unescape
from time import thread_time
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypedDict

from django.http import Http404, HttpResponse
from django.utils.html import escape, format_html, format_html_join, strip_tags
from django.utils.safestring import SafeData, mark_safe
from django.utils.translation import gettext
from lxml import etree
from siphashc import siphash

from weblate.checks.stats import defer_check_stats, schedule_component_check_stats
from weblate.utils.classloader import ClassLoaderProtocol
from weblate.utils.docs import DocVersionsMixin, get_doc_url
from weblate.utils.html import format_html_join_comma
from weblate.utils.tracing import start_span
from weblate.utils.xml import parse_xml

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from django.utils.safestring import SafeString
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.trans.models import Component, Unit
    from weblate.trans.models.unit import UnitQuerySet
    from weblate.utils.html import HTMLTag

    from .flags import Flags
    from .models import Check

FixupType = (
    tuple[Literal["regex"], str, str, str] | tuple[Literal["plurals"], list[str]]
)
type HighlightKind = Literal["grammar", "markup", "syntax"]
MAX_REPLACEMENT_LENGTH = 1_000_000


@dataclass(frozen=True, slots=True)
class Highlight:
    """Highlighted source span and its translation semantics."""

    start: int
    end: int
    text: str
    kind: HighlightKind = "syntax"
    group: str | None = None
    role: str | None = None
    translatable: bool = False
    forbidden_text: tuple[str, ...] = ()
    # Fixed portions of an HTML tag share one editor insertion action.
    html_tag: HTMLTag | None = None


class MissingExtraDict(TypedDict, total=False):
    missing: list[str]
    extra: list[str]
    errors: list[str]


def merge_diagnostics(failures: Iterable[MissingExtraDict]) -> MissingExtraDict:
    """Combine alternative diagnostics without losing repeated markup counts."""
    failures = list(failures)
    result: MissingExtraDict = {}
    key: Literal["missing", "extra", "errors"]
    for key in ("missing", "extra", "errors"):
        counts: Counter[str] = Counter()
        for failure in failures:
            if key in failure:
                counts |= Counter(failure[key])
                result[key] = sorted(counts.elements())
    return result


@dataclass(slots=True)
class AlternativeCheckBudget:
    deadline: float
    incomplete: bool = False


_alternative_budget: ContextVar[AlternativeCheckBudget | None] = ContextVar(
    "alternative_check_budget", default=None
)


@contextmanager
def alternative_check_deadline(
    deadline: float | None,
) -> Generator[AlternativeCheckBudget | None]:
    """Share a CPU deadline across checks used only for suggestion display."""
    budget = AlternativeCheckBudget(deadline) if deadline is not None else None
    token = _alternative_budget.set(budget)
    try:
        yield budget
    finally:
        _alternative_budget.reset(token)


def check_alternatives[T](
    sources: list[str], targets: list[str], check: Callable[[str, str], T]
) -> Generator[list[T]]:
    """Check independent alternatives, stopping at the first matching source."""
    budget = _alternative_budget.get()
    for target in targets:
        failures: list[T] = []
        for source in sources:
            if budget is not None and thread_time() >= budget.deadline:
                budget.incomplete = True
                return
            failure = check(source, target)
            if not failure:
                failures = []
                break
            failures.append(failure)
        yield failures


class BaseCheck(ClassLoaderProtocol, DocVersionsMixin):
    """Basic class for checks."""

    check_id = ""
    name: StrOrPromise = ""
    description: StrOrPromise = ""
    target = False
    source = False
    glossary = False
    ignore_untranslated = True
    ignore_readonly = True
    default_disabled = False
    propagates: Literal["source", "target"] | None = None
    param_type: Callable[[tuple[str, ...]], Any] | None = None
    always_display = False
    batch_project_wide = False
    skip_suggestions = False
    extra_enable_strings: tuple[str, ...] = ()

    def get_identifier(self) -> str:
        return self.check_id

    def __init__(self) -> None:
        id_dash = self.check_id.replace("_", "-")
        self.url_id = f"check:{self.check_id}"
        self.doc_id = f"check-{id_dash}"
        self.enable_string = id_dash
        self.ignore_string = f"ignore-{id_dash}"

    def is_ignored(self, all_flags: Flags) -> bool:
        return self.ignore_string in all_flags or "ignore-all-checks" in all_flags

    def should_skip(self, unit: Unit) -> bool:
        """Check whether we should skip processing this unit."""
        all_flags = unit.all_flags
        # Is this check ignored
        if self.is_ignored(all_flags):
            return True

        # Is this disabled by default
        if self.default_disabled:
            return not all_flags.has_any(
                {self.enable_string, *self.extra_enable_strings}
            )

        # Enabled by default
        return False

    def ignore_state(self, unit: Unit) -> bool:
        if unit.readonly and not self.ignore_readonly:
            return False
        return self.ignore_untranslated and (not unit.state or unit.readonly)

    def applies_to_propagated_unit(self, unit: Unit) -> bool:
        """Use the same check selection as an ordinary unit check update."""
        from weblate.checks.models import CHECKS  # ruff: ignore[import-outside-top-level]

        if unit.translation.component.is_glossary:
            checks = CHECKS.glossary
        elif unit.is_source:
            checks = CHECKS.source
        elif unit.readonly:
            return False
        elif unit.state:
            checks = CHECKS.target
        else:
            checks = CHECKS.target_untranslated
        return self.check_id in checks

    def evaluate_propagated(self, units: UnitQuerySet) -> Iterable[tuple[Unit, bool]]:
        """Evaluate just this check; custom checks can override for bulk evaluation."""
        for unit in units.iterator(chunk_size=500):
            failed = False
            if self.applies_to_propagated_unit(unit):
                sources = unit.get_effective_source_plurals()
                if unit.is_source and not unit.translation.component.is_glossary:
                    failed = bool(self.check_source(sources, unit))
                else:
                    failed = bool(
                        self.check_target_with_flags(
                            sources, unit.get_target_plurals(), unit, unit.all_flags
                        )
                    )
            yield unit, failed

    def should_display(self, unit: Unit) -> bool:
        """Display the check always, not only when failing."""
        if self.ignore_state(unit):
            return False
        if self.should_skip(unit):
            return False
        # Display if enabled and the check is not triggered
        return self.always_display and self.check_id not in unit.all_checks_names

    def check_target(self, sources: list[str], targets: list[str], unit: Unit) -> bool:
        """Check target strings."""
        # No checking of untranslated units (but we do check needs editing ones)
        if self.ignore_state(unit):
            return False
        if self.should_skip(unit):
            return False
        if self.check_id in unit.check_cache:
            return unit.check_cache[self.check_id]
        unit.check_cache[self.check_id] = result = self.check_target_unit(
            sources, targets, unit
        )
        return result

    def check_target_with_flags(
        self, sources: list[str], targets: list[str], unit: Unit, all_flags: Flags
    ) -> bool:
        """Check target strings with precomputed flags."""
        # Only inline the base target-check flow for checks that did not
        # override it. Custom should_skip() and check_target() methods can
        # inspect arbitrary unit state.
        if (
            self.__class__.should_skip is BaseCheck.should_skip
            and self.__class__.check_target is BaseCheck.check_target
        ):
            if self.ignore_state(unit):
                return False
            if self.is_ignored(all_flags):
                return False
            if self.default_disabled and not all_flags.has_any(
                {self.enable_string, *self.extra_enable_strings}
            ):
                return False
            if self.check_id in unit.check_cache:
                return unit.check_cache[self.check_id]
            unit.check_cache[self.check_id] = result = self.check_target_unit(
                sources, targets, unit
            )
            return result
        return self.check_target(sources, targets, unit)

    def check_target_generator(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> Generator[bool | MissingExtraDict]:
        """Check single unit, handling plurals."""
        # Singular units do not need plural metadata or PluralMapper.
        if len(sources) == 1 and len(targets) == 1:
            yield self.check_single(sources[0], targets[0], unit)
            return

        if unit.has_multiple_values(sources, targets):
            # Each target alternative can correspond to any source alternative.
            for failures in check_alternatives(
                sources,
                targets,
                lambda source, target: self.check_single(source, target, unit),
            ):
                if failures:
                    yield (
                        merge_diagnostics(
                            failure for failure in failures if isinstance(failure, dict)
                        )
                        or True
                    )
                else:
                    yield False
            return

        # ruff: ignore[import-outside-top-level]
        from weblate.lang.models import (
            PluralMapper,
        )

        source_plural = unit.effective_source_plural
        target_plural = unit.translation.plural
        if len(sources) != source_plural.number or len(targets) != target_plural.number:
            for target in targets:
                yield self.check_single(sources[-1], target, unit)
        else:
            plural_mapper = PluralMapper(source_plural, target_plural)
            for source, target in plural_mapper.zip(sources, targets, unit):
                yield self.check_single(source, target, unit)

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        """Check single unit, handling plurals."""
        # Avoid creating a generator for the common singular case.
        if len(sources) == 1 and len(targets) == 1:
            return bool(self.check_single(sources[0], targets[0], unit))
        return any(self.check_target_generator(sources, targets, unit))

    def check_single(
        self, source: str, target: str, unit: Unit
    ) -> bool | MissingExtraDict:
        """Check for single phrase, not dealing with plurals."""
        raise NotImplementedError

    def check_source(self, sources: list[str], unit: Unit) -> bool:
        """Check source strings."""
        if self.should_skip(unit):
            return False
        return self.check_source_alternatives(sources, unit)

    def check_source_with_flags(
        self, sources: list[str], unit: Unit, all_flags: Flags
    ) -> bool:
        """Check source strings with precomputed flags."""
        # Only inline the base skip logic for checks that did not override it.
        # Custom should_skip() methods can inspect arbitrary unit state.
        if self.__class__.should_skip is BaseCheck.should_skip:
            if self.is_ignored(all_flags):
                return False
            if self.default_disabled and not all_flags.has_any(
                {self.enable_string, *self.extra_enable_strings}
            ):
                return False
            return self.check_source_alternatives(sources, unit)
        return self.check_source(sources, unit)

    def check_source_alternatives(self, sources: list[str], unit: Unit) -> bool:
        """Check independent alternatives without assigning a singular form."""
        if unit.has_multiple_values(sources, []):
            return any(self.check_source_unit([source], unit) for source in sources)
        return self.check_source_unit(sources, unit)

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        """Check source string."""
        raise NotImplementedError

    def check_chars(self, source: str, target: str, pos: int, chars: set[str]) -> bool:
        """Check whether characters are present."""
        try:
            src = source[pos]
            tgt = target[pos]
        except IndexError:
            return False

        return (src in chars) != (tgt in chars)

    def get_doc_url(self, user: User | None = None) -> str:
        """Return link to documentation."""
        return get_doc_url("user/checks", self.doc_id, user=user)

    def check_highlight(self, source: str, unit: Unit) -> Iterable[Highlight]:
        """
        Return parts of the text that match to highlight them.

        Result contains highlighted spans with semantic information used by
        formatting, automatic translation cleanup, and LLM structured
        placeholders.
        """
        return []

    def get_description(self, check_obj: Check) -> StrOrPromise:
        return self.description

    def get_plain_description(self, check_obj: Check) -> str:
        """Return description text suitable for an escaped HTML attribute."""
        description = str(self.get_description(check_obj))
        if isinstance(description, SafeData):
            # Dynamic checks separate individual errors with HTML line breaks.
            description = re.sub(r"<br\s*/?>", "\n", description, flags=re.IGNORECASE)
            return unescape(strip_tags(description))
        return description

    def get_documentation_description(self) -> str:
        """Return the description formatted for reStructuredText documentation."""
        return str(self.description).replace("\\", "\\\\")

    def get_fixup(self, unit: Unit) -> Iterable[FixupType] | None:
        return None

    def render(self, request: AuthenticatedHttpRequest, unit: Unit) -> HttpResponse:
        msg = "Not supported"
        raise Http404(msg)

    def get_cache_key(self, unit: Unit, pos: int) -> str:
        return f"check:{self.check_id}:{unit.pk}:{siphash('Weblate   Checks', unit.all_flags.format())}:{pos}"

    def get_replacement_function(
        self, unit: Unit, *, max_length: int | None = None
    ) -> Callable[[str], str]:
        def validate_length(content: str) -> str:
            if max_length is not None and len(content) > max_length:
                msg = "Replacement expansion limit exceeded"
                raise ValueError(msg)
            return content

        def strip_xml(content: str) -> str:
            validate_length(content)
            try:
                tree = parse_xml(f"<x>{content}</x>")
            except etree.XMLSyntaxError:
                return content
            return etree.tostring(tree, encoding="unicode", method="text")

        def noop(content: str) -> str:
            return validate_length(content)

        flags = unit.all_flags

        # chain XML striping if needed
        replacement = strip_xml if "xml-text" in flags else noop

        if not flags.has_value("replacements"):
            return replacement

        # Parse the flag
        try:
            replacements = flags.get_value("replacements")
        except ValueError:
            return replacement
        # Create dict from that
        replacements = dict(
            replacements[pos : pos + 2] for pos in range(0, len(replacements), 2)
        )
        replacement_limit = (
            max_length if max_length is not None else MAX_REPLACEMENT_LENGTH
        )
        if (
            sum(len(key) + len(value) for key, value in replacements.items())
            > replacement_limit
        ):
            msg = "Replacement expansion limit exceeded"
            raise ValueError(msg)

        # Build regexp matcher
        pattern = re.compile("|".join(re.escape(key) for key in replacements))

        def replace_text(text: str) -> str:
            if len(text) > replacement_limit:
                msg = "Replacement expansion limit exceeded"
                raise ValueError(msg)
            content = validate_length(replacement(text))
            if len(content) > replacement_limit:
                msg = "Replacement expansion limit exceeded"
                raise ValueError(msg)
            parts: list[str] = []
            length = 0
            previous = 0
            for match in pattern.finditer(content):
                value = replacements[match.group(0)]
                length += match.start() - previous + len(value)
                if length > replacement_limit:
                    msg = "Replacement expansion limit exceeded"
                    raise ValueError(msg)
                parts.extend((content[previous : match.start()], value))
                previous = match.end()
            if length + len(content) - previous > replacement_limit:
                msg = "Replacement expansion limit exceeded"
                raise ValueError(msg)
            parts.append(content[previous:])
            return "".join(parts)

        return replace_text


class CodeDescriptionMixin(BaseCheck):
    """Render literal examples for HTML, plain text, and documentation."""

    description_template: StrOrPromise
    description_values: ClassVar[dict[str, str]]

    def get_description(self, check_obj: Check) -> SafeString:
        return format_html(
            escape(self.description_template),
            **{
                key: format_html("<code>{}</code>", value)
                for key, value in self.description_values.items()
            },
        )

    def get_plain_description(self, check_obj: Check) -> str:
        return str(self.description_template).format(**self.description_values)

    def get_documentation_description(self) -> str:
        # Backslashes are literal inside RST inline code, unlike surrounding prose.
        return (
            str(self.description_template)
            .replace("\\", "\\\\")
            .format(
                **{
                    key: f"``{value}``"
                    for key, value in self.description_values.items()
                }
            )
        )


class BatchCheckMixin(BaseCheck):
    def unit_has_check(self, unit: Unit) -> bool:
        if hasattr(unit, "has_check"):
            return unit.has_check(self.check_id)
        return self.check_id in unit.all_checks_names

    def handle_batch(self, unit: Unit, component: Component) -> bool:
        component.batched_checks.add(self.check_id)
        return self.unit_has_check(unit)

    def check_component(self, component: Component) -> Iterable[Unit]:
        raise NotImplementedError

    def perform_batch(self, component: Component) -> None:
        from weblate.checks.locks import (  # ruff: ignore[import-outside-top-level]
            check_boundary_lock,
            check_component_session_read_lock,
        )

        propagated = self.check_id in {"inconsistent", "reused"}
        with defer_check_stats(), ExitStack() as stack:
            if propagated:
                stack.enter_context(check_component_session_read_lock(component))
            if (propagated or self.batch_project_wide) and (
                component.allow_translation_propagation
            ):
                stack.enter_context(
                    check_boundary_lock(component.project, component.name)
                )
            with start_span(op="check.perform_batch", name=self.check_id):
                self._perform_batch(component)

    def _perform_batch(self, component: Component) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.checks.models import (
            Check,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import (
            Component,
        )

        handled = set()
        create = []
        components = {}
        for unit in self.check_component(component):
            # Glossary entries are peers for propagated checks, but normal
            # check selection never runs inconsistent/reused on them.
            if self.check_id in {"inconsistent", "reused"} and not (
                self.applies_to_propagated_unit(unit)
            ):
                continue
            # Handle ignore flags
            if self.should_skip(unit):
                continue
            handled.add(unit.pk)

            # Check is already there
            if self.unit_has_check(unit):
                continue

            create.append(Check(unit=unit, dismissed=False, name=self.check_id))
            components[unit.translation.component.id] = unit.translation.component

        create.sort(key=lambda check: (check.unit_id, check.name))
        Check.objects.bulk_create(create, batch_size=500, ignore_conflicts=True)

        # Delete stale checks
        stale_checks = Check.objects.exclude(unit_id__in=handled)
        if self.batch_project_wide and component.allow_translation_propagation:
            from weblate.trans.propagation import propagation_filter  # ruff: ignore[import-outside-top-level]

            stale_checks = stale_checks.filter(
                propagation_filter(
                    component.project, "unit__translation__component__", component.name
                ),
                unit__translation__component__allow_translation_propagation=True,
                name=self.check_id,
            )
            for current in Component.objects.filter(
                pk__in=stale_checks.values_list(
                    "unit__translation__component", flat=True
                )
            ):
                components[current.pk] = current
            stale_checks.delete()
        else:
            stale_checks = stale_checks.filter(
                unit__translation__component=component,
                name=self.check_id,
            )
            if stale_checks.delete()[0]:
                components[component.id] = component

        # Invalidate stats in case there were changes
        for current in components.values():
            if (
                component.refresh_peer_source_checks
                and self.check_id in {"inconsistent", "reused"}
                and not current.is_glossary
            ):
                from weblate.checks.models import CHECKS  # ruff: ignore[import-outside-top-level]

                # Boundary-wide batches can change warnings on peers outside
                # the initiating component. The propagation lock is already held,
                # including for source checks using the same boundary.
                for check in CHECKS.source.values():
                    if isinstance(check, BatchCheckMixin):
                        check._perform_batch(current)  # ruff: ignore[private-member-access]
            schedule_component_check_stats(current)


class TargetCheck(BaseCheck):
    """Basic class for target checks."""

    target = True

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        """We don't check source strings here."""
        return False

    def check_single(
        self, source: str, target: str, unit: Unit
    ) -> bool | MissingExtraDict:
        """Check one phrase, optionally returning failure diagnostics."""
        raise NotImplementedError

    def format_value(self, value: str) -> StrOrPromise:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.formatting import Formatter

        fmt = Formatter(0, value, None, None, None, None, None)
        fmt.parse()
        return format_html(
            """<span class="hlcheck" data-value="{}">{}</span>""", value, fmt.format()
        )

    def get_values_text(self, message: str, values: Iterable[str]) -> StrOrPromise:
        return format_html(
            message,
            format_html_join_comma(
                "{}",
                ((self.format_value(value),) for value in sorted(values)),
            ),
        )

    def get_missing_text(self, values: Iterable[str]) -> StrOrPromise:
        return self.get_values_text(
            gettext("The following format strings are missing: {}"), values
        )

    def get_extra_text(self, values: Iterable[str]) -> StrOrPromise:
        return self.get_values_text(
            gettext("The following format strings are extra: {}"), values
        )

    def get_errors_text(self, values: Iterable[str]) -> StrOrPromise:
        return format_html_join(
            mark_safe("<br />"),
            "{}",
            (
                (value,)
                for value in (gettext("The following errors were found:"), *values)
            ),
        )

    def format_string(self, string: str) -> str:
        """Format parsed format string into human readable value."""
        return string

    def format_result(self, result: MissingExtraDict) -> Iterable[StrOrPromise]:
        if missing := result.get("missing"):
            yield self.get_missing_text(self.format_string(x) for x in set(missing))
        if extra := result.get("extra"):
            yield self.get_extra_text(self.format_string(x) for x in set(extra))
        if errors := result.get("errors"):
            yield self.get_errors_text(set(errors))


class PluralResultDescriptionMixin(TargetCheck):
    """
    Build check descriptions by merging MissingExtraDict results across plurals.

    For checks whose ``check_single`` returns a ``MissingExtraDict`` (missing,
    extra, and/or errors), this merges those results from every plural form and
    formats them into the check description.
    """

    def get_description(self, check_obj: Check) -> StrOrPromise:
        unit = check_obj.unit

        errors: list[StrOrPromise] = []

        # Merge plurals
        results: MissingExtraDict = {}
        for result in self.check_target_generator(
            unit.get_effective_source_plurals(), unit.get_target_plurals(), unit
        ):
            if not isinstance(result, dict):
                continue
            if missing := result.get("missing"):
                results.setdefault("missing", []).extend(missing)
            if extra := result.get("extra"):
                results.setdefault("extra", []).extend(extra)
            if result_errors := result.get("errors"):
                results.setdefault("errors", []).extend(result_errors)
        if any(results.values()):
            errors.extend(self.format_result(results))
        if errors:
            return format_html_join(
                mark_safe("<br />"),
                "{}",
                ((error,) for error in errors),
            )
        return super().get_description(check_obj)


class SourceCheck(BaseCheck):
    """Basic class for source checks."""

    source = True

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        """Check source string."""
        raise NotImplementedError


class ParametrizedCheck(BaseCheck):
    default_disabled = True

    def get_value(self, unit: Unit) -> Any:  # ruff: ignore[any-type]
        return unit.all_flags.get_value(self.enable_string)

    def has_value(self, unit: Unit) -> bool:
        return unit.all_flags.has_value(self.enable_string)

    def get_description(self, check_obj: Check) -> StrOrPromise:
        try:
            self.get_value(check_obj.unit)
        except ValueError as error:
            return format_html(
                gettext("Could not parse {} flag: {}"), self.enable_string, error
            )
        return super().get_description(check_obj)


class TargetCheckParametrized(ParametrizedCheck, TargetCheck):
    """Basic class for target checks with flag value."""

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        """Check flag value."""
        if unit.all_flags.has_value(self.enable_string):
            try:
                value = self.get_value(unit)
            except ValueError:
                # Value is present, but is syntactically invalid
                return True
            return self.check_target_params(sources, targets, unit, value)
        return False

    def check_target_params(
        self,
        sources: list[str],
        targets: list[str],
        unit: Unit,
        value: Any,  # ruff: ignore[any-type]
    ) -> bool:
        raise NotImplementedError

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """We don't check single phrase here."""
        return False


class CountingCheck(TargetCheck):
    """Check whether there is same count of given string."""

    string = ""

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        if not target or not source:
            return False
        return source.count(self.string) != target.count(self.string)
