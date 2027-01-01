# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import math
from itertools import batched
from typing import TYPE_CHECKING, ClassVar, NotRequired, TypedDict, cast

from django.db.models import F, Prefetch, Q
from django.utils.translation import gettext_lazy, override, to_language

from weblate.addons.base import BaseAddon
from weblate.addons.events import (
    AddonActivityLogReason,
    AddonEvent,
    AddonEventOutcome,
    AddonEventResult,
)
from weblate.addons.forms import GenerateForm, PseudolocaleAddonForm
from weblate.checks.flags import Flags
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Translation
from weblate.trans.validators import (
    MAX_TRANSLATION_ALTERNATIVES,
    MAX_TRANSLATION_TOTAL_LENGTH,
    TranslationTextTooLongError,
    get_translation_text_max_length,
)
from weblate.utils.errors import report_error
from weblate.utils.render import render_template
from weblate.utils.site import get_site_url
from weblate.utils.state import (
    STATE_EMPTY,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.stats import prefetch_stats

if TYPE_CHECKING:
    from collections.abc import Iterable

    from weblate.trans.models import Category, Component, Project, Unit
    from weblate.utils.state import StringState


class GenerateFileAddonConfiguration(TypedDict):
    filename: str
    template: str
    scope: NotRequired[str]


class GenerateFileAddon(
    BaseAddon[GenerateFileAddonConfiguration, GenerateFileAddonConfiguration]
):
    events: ClassVar[set[AddonEvent]] = {
        AddonEvent.EVENT_PRE_COMMIT,
        AddonEvent.EVENT_INSTALL,
        AddonEvent.EVENT_POST_ADD,
        AddonEvent.EVENT_POST_REMOVE,
        AddonEvent.EVENT_COMPONENT_UPDATE,
    }
    name = "weblate.generate.generate"
    verbose = gettext_lazy("Statistics generator")
    description = gettext_lazy(
        "Generates a file containing detailed info about the translation status."
    )
    settings_form = GenerateForm
    multiple = True
    icon = "poll.svg"

    def normalize_configuration(
        self, configuration: GenerateFileAddonConfiguration
    ) -> GenerateFileAddonConfiguration:
        return {"scope": "translation", **configuration}

    def generate_component(self, component: Component) -> str | None:
        configuration = self.configuration
        filename = self.render_repo_filename(
            configuration["filename"], component=component
        )
        if filename is None:
            return None
        translations = []
        for translation in prefetch_stats(
            component.translation_set.select_related("language").order_by(
                "language_code"
            )
        ):
            language = translation.language
            with override(to_language(language.code)):
                native_name = language.get_localized_name()
            translations.append(
                {
                    "language_code": translation.language_code,
                    "language_name": language.get_name(),
                    "language_native_name": native_name,
                    "language_direction": language.direction,
                    "filename": translation.filename,
                    "url": get_site_url(translation.get_absolute_url()),
                    "is_source": translation.is_source,
                    "stats": translation.stats.get_data(),
                }
            )
        with override("en"):
            content = render_template(
                configuration["template"],
                component=component,
                translations=translations,
            )
        self.write_repo_file(filename, content)
        return filename

    def sync_component(self, component: Component) -> AddonEventOutcome | None:
        if self.configuration["scope"] != "component":
            return AddonEventOutcome.skipped(AddonActivityLogReason.NOT_APPLICABLE)
        with component.repository.lock:
            filename = self.generate_component(component)
            if filename is None:
                return AddonEventOutcome.error(AddonActivityLogReason.INVALID_OUTPUT)
            self.commit_and_push(component, files=[filename])
        return None

    def component_update(
        self, component: Component, activity_log_id: int | None = None
    ) -> AddonEventOutcome | None:
        return self.sync_component(component)

    def sync_translation(self, translation: Translation) -> AddonEventOutcome | None:
        if self.configuration["scope"] != "component":
            return AddonEventOutcome.skipped(AddonActivityLogReason.NOT_APPLICABLE)
        with translation.component.repository.lock:
            filename = self.generate_component(translation.component)
            if filename is None:
                return AddonEventOutcome.error(AddonActivityLogReason.INVALID_OUTPUT)
            translation.addon_commit_files.append(filename)
        return None

    def post_add(
        self, translation: Translation, activity_log_id: int | None = None
    ) -> AddonEventOutcome | None:
        return self.sync_translation(translation)

    def post_remove(
        self, translation: Translation, activity_log_id: int | None = None
    ) -> AddonEventOutcome | None:
        return self.sync_translation(translation)

    @classmethod
    def can_install(
        cls,
        *,
        component: Component | None = None,
        category: Category | None = None,
        project: Project | None = None,
    ) -> bool:
        if component is not None and not component.translation_set.exists():
            return False
        return super().can_install(
            component=component, category=category, project=project
        )

    def pre_commit(
        self,
        translation: Translation,
        author: str,
        store_hash: bool,
        activity_log_id: int | None = None,
    ) -> AddonEventOutcome | None:
        if self.configuration["scope"] == "component":
            return self.sync_translation(translation)
        configuration = self.configuration
        filename = self.render_repo_filename(configuration["filename"], translation)
        if not filename:
            return AddonEventOutcome.error(AddonActivityLogReason.INVALID_OUTPUT)
        with override("en"):
            content = render_template(
                configuration["template"], translation=translation
            )
        self.write_repo_file(filename, content)
        # For pre_commit hook
        translation.addon_commit_files.append(filename)
        # For post_install hook
        self.extra_files.append(filename)
        return None

    def post_install(
        self,
        component: Component,
        store_hash: bool,
        activity_log_id: int | None = None,
    ) -> AddonEventOutcome | None:
        if self.configuration["scope"] == "component":
            return self.sync_component(component)
        result = None
        with component.repository.lock:
            for translation in component.translation_set.exclude(
                language_id=cast("int", component.source_language_id)
            ).iterator():
                outcome = self.pre_commit(translation, "", store_hash, activity_log_id)
                if result is None and outcome is not None:
                    result = outcome
            self.commit_and_push(component)
        return result


class LocaleGenerateAddonBase(BaseAddon):
    events: ClassVar[set[AddonEvent]] = {
        AddonEvent.EVENT_COMPONENT_UPDATE,
        AddonEvent.EVENT_DAILY,
    }
    multiple = True
    icon = "language.svg"

    @staticmethod
    def get_too_long_result(too_long_unit_ids: set[int]) -> AddonEventResult:
        """Report strings left unchanged in the add-on activity log."""
        if not too_long_unit_ids:
            return None
        return {"skipped_too_long": len(too_long_unit_ids)}

    def map_strings(self, units: Iterable[Unit]) -> dict[int, Unit]:
        return {cast("int", unit.source_unit_id): unit for unit in units}

    def fetch_strings(self, translation: Translation, query: Q) -> dict[int, Unit]:
        return self.map_strings(
            translation.unit_set.filter(query).select_related("source_unit")
        )

    def generate_translation(
        self,
        source_translation: Translation,
        target_translation: Translation,
        query: Q,
        *,
        prefix: str = "",
        suffix: str = "",
        var_prefix: str = "",
        var_suffix: str = "",
        var_multiplier: float = 0.0,
        target_state: StringState = STATE_TRANSLATED,
        sources: dict[int, Unit] | None = None,
        targets: dict[int, Unit] | None = None,
        too_long_unit_ids: set[int] | None = None,
    ) -> int:
        from weblate.checks.tasks import (  # ruff: ignore[import-outside-top-level]
            PROPAGATED_CHECK_REFRESH_BATCH_SIZE,
            coalesce_pending_propagated_check_refreshes,
        )

        updated = 0
        if sources is None:
            sources = self.fetch_strings(
                source_translation, Q(state__gte=STATE_TRANSLATED)
            )
        if targets is None:
            targets = self.fetch_strings(target_translation, query)
        for batch in batched(targets.items(), PROPAGATED_CHECK_REFRESH_BATCH_SIZE):
            with coalesce_pending_propagated_check_refreshes():
                for source_id, unit in batch:
                    if source_id not in sources:
                        continue
                    source_strings = sources[source_id].get_target_plurals(
                        target_translation.plural.number
                    )
                    last_string = ""
                    for i, source_string in enumerate(source_strings):
                        if source_string:
                            last_string = source_string
                        else:
                            source_strings[i] = last_string
                    multiplier = min(max(var_multiplier, 0), 10)
                    if math.isnan(multiplier):
                        multiplier = 0
                    multipliers = [
                        int(multiplier * len(source)) for source in source_strings
                    ]
                    max_length = get_translation_text_max_length(unit)
                    generated = bool(
                        prefix
                        or suffix
                        or (any(multipliers) and (var_prefix or var_suffix))
                    )
                    lengths = [
                        len(source)
                        + len(prefix)
                        + len(suffix)
                        + multi * (len(var_prefix) + len(var_suffix))
                        for source, multi in zip(
                            source_strings, multipliers, strict=True
                        )
                    ]
                    if generated and (
                        any(length > max_length for length in lengths)
                        or (
                            unit.translation.component.is_multivalue
                            and (
                                len(lengths) > MAX_TRANSLATION_ALTERNATIVES
                                or sum(lengths) > MAX_TRANSLATION_TOTAL_LENGTH
                            )
                        )
                    ):
                        if too_long_unit_ids is not None:
                            too_long_unit_ids.add(unit.pk)
                        continue
                    new_strings = [
                        f"{prefix}{var_prefix * multi}{source}{var_suffix * multi}{suffix}"
                        for source, multi in zip(
                            source_strings, multipliers, strict=True
                        )
                    ]
                    target_strings = unit.get_target_plurals()
                    if new_strings != target_strings or unit.state < STATE_TRANSLATED:
                        try:
                            unit.translate(
                                self.user,
                                new_strings,
                                target_state,
                                change_action=ActionEvents.AUTO,
                                propagate=False,
                                # Copied stored source text is not limited, as it comes
                                # from the repository, only generated text is
                                validate_length=new_strings != source_strings,
                            )
                        except TranslationTextTooLongError:
                            if too_long_unit_ids is not None:
                                too_long_unit_ids.add(unit.pk)
                            continue
                        updated += 1
        if updated > 0:
            target_translation.invalidate_cache()
        return updated

    def daily_component(
        self,
        component: Component,
        activity_log_id: int | None = None,
    ) -> AddonEventResult:
        raise NotImplementedError

    def component_update(
        self, component: Component, activity_log_id: int | None = None
    ) -> AddonEventResult:
        raise NotImplementedError


class PseudolocaleAddon(LocaleGenerateAddonBase):
    name = "weblate.generate.pseudolocale"
    verbose = gettext_lazy("Pseudolocale generation")
    description = gettext_lazy(
        "Generates a translation by adding prefix and suffix "
        "to source strings automatically."
    )
    settings_form = PseudolocaleAddonForm
    user_name = "pseudolocale"
    user_verbose = "Pseudolocale add-on"
    version_added = "4.5"

    def daily_component(
        self,
        component: Component,
        activity_log_id: int | None = None,
    ) -> AddonEventResult:
        # Check all strings
        query = Q(state__lte=STATE_TRANSLATED)
        if self.instance.configuration.get("include_readonly", False):
            query |= Q(state=STATE_READONLY)
        return self.do_update(component, query)

    def component_update(
        self, component: Component, activity_log_id: int | None = None
    ) -> AddonEventResult:
        # Update only untranslated strings
        return self.do_update(component, Q(state__lt=STATE_TRANSLATED))

    def get_target_translation(self, component: Component) -> Translation:
        return component.translation_set.get(pk=self.instance.configuration["target"])

    def do_update(self, component: Component, query: Q) -> AddonEventResult:
        try:
            source_translation = component.translation_set.get(
                pk=self.instance.configuration["source"]
            )
            target_translation = self.get_target_translation(component)
        except Translation.DoesNotExist:
            # Uninstall misconfigured add-on
            report_error("add-on error", project=component.project)
            self.instance.disable(user=self.user)
            return None
        var_multiplier = self.instance.configuration.get("var_multiplier")
        # As it is optional, it can be stored as None
        if var_multiplier is None:
            var_multiplier = 0.1
        too_long: set[int] = set()
        self.generate_translation(
            source_translation,
            target_translation,
            prefix=self.instance.configuration.get("prefix", ""),
            suffix=self.instance.configuration.get("suffix", ""),
            var_prefix=self.instance.configuration.get("var_prefix", ""),
            var_suffix=self.instance.configuration.get("var_suffix", ""),
            var_multiplier=var_multiplier,
            query=query,
            too_long_unit_ids=too_long,
        )
        return self.get_too_long_result(too_long)

    def post_uninstall(self) -> None:
        if self.instance.component:
            try:
                target_translation = self.get_target_translation(
                    self.instance.component
                )
            except Translation.DoesNotExist:
                pass
            else:
                flags = Flags(target_translation.check_flags)
                flags.remove("ignore-all-checks")
                target_translation.check_flags = flags.format_for_storage()
                target_translation.save(update_fields=["check_flags"])
        super().post_uninstall()

    def post_configure_run(self) -> None:
        super().post_configure_run()
        if self.instance.component:
            try:
                target_translation = self.get_target_translation(
                    self.instance.component
                )
            except Translation.DoesNotExist:
                pass
            else:
                flags = Flags(target_translation.check_flags)
                flags.merge("ignore-all-checks")
                target_translation.check_flags = flags.format_for_storage()
                target_translation.save(update_fields=["check_flags"])


class PrefillAddon(LocaleGenerateAddonBase):
    name = "weblate.generate.prefill"
    verbose = gettext_lazy("Prefill translation with source")
    description = gettext_lazy("Fills in translation strings with source string.")
    user_name = "prefill"
    user_verbose = "Prefill add-on"
    version_added = "4.11"

    def daily_component(
        self,
        component: Component,
        activity_log_id: int | None = None,
    ) -> AddonEventResult:
        # Check all strings
        return self.do_update(component)

    def component_update(
        self, component: Component, activity_log_id: int | None = None
    ) -> AddonEventResult:
        # Update only untranslated strings
        return self.do_update(component)

    def do_update(self, component: Component) -> AddonEventResult:
        source_translation = component.source_translation
        updated = 0
        too_long: set[int] = set()
        for translation in component.translation_set.prefetch():
            if translation.is_source:
                continue
            updated += self.generate_translation(
                source_translation,
                translation,
                target_state=STATE_NEEDS_REWRITING,
                query=Q(state=STATE_EMPTY),
                too_long_unit_ids=too_long,
            )
        if updated:
            # Commit generated changes to the files
            component.commit_pending("add-on", None)
        return self.get_too_long_result(too_long)


class FillReadOnlyAddon(LocaleGenerateAddonBase):
    name = "weblate.generate.fill_read_only"
    verbose = gettext_lazy("Fill read-only strings with source")
    description = gettext_lazy(
        "Fills in translation of read-only strings with source string."
    )
    user_name = "fill"
    user_verbose = "Fill read-only add-on"
    version_added = "4.18"

    def daily_component(
        self,
        component: Component,
        activity_log_id: int | None = None,
    ) -> AddonEventResult:
        return self.do_update(component)

    def component_update(
        self, component: Component, activity_log_id: int | None = None
    ) -> AddonEventResult:
        return self.do_update(component)

    def do_update(self, component: Component) -> AddonEventResult:
        query = Q(state=STATE_READONLY) & ~Q(target=F("source"))
        source_translation = component.source_translation
        unit_prefetch = Prefetch(
            "unit_set",
            queryset=source_translation.unit_set.model.objects.filter(query),
            to_attr="fill_read_only_units",
        )
        translations = list(
            component.translation_set.select_related("plural")
            .prefetch()
            .prefetch_related(unit_prefetch)
        )
        source_translation = next(
            translation for translation in translations if translation.is_source
        )
        sources = self.fetch_strings(source_translation, Q(state__gte=STATE_TRANSLATED))
        updated = 0
        too_long: set[int] = set()
        for translation in translations:
            if translation.is_source:
                continue
            updated += self.generate_translation(
                source_translation,
                translation,
                target_state=STATE_READONLY,
                query=query,
                sources=sources,
                targets=self.map_strings(translation.fill_read_only_units),
                too_long_unit_ids=too_long,
            )
        if updated:
            # Commit generated changes to the files
            component.commit_pending("add-on", None)
        return self.get_too_long_result(too_long)
