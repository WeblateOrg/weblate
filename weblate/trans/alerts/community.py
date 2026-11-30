# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models import Q, prefetch_related_objects
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy

from weblate.accounts.data import NotificationFrequency
from weblate.addons.models import ADDONS
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.base import AlertCategory, AlertSeverity, BaseAlert
from weblate.trans.alerts.registry import register
from weblate.trans.alerts.vcs import MergeFailure
from weblate.utils.docs import get_doc_url

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django_stubs_ext import StrOrPromise

    from weblate.accounts.notifications import Notification
    from weblate.auth.models import User
    from weblate.trans.models.component import Component


XGETTEXT_ALERT_SUFFIXES = {
    ".c",
    ".cc",
    ".cpp",
    ".cs",
    ".go",
    ".h",
    ".hpp",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".m",
    ".mm",
    ".php",
    ".pl",
    ".py",
    ".rb",
    ".rs",
    ".swift",
    ".ts",
    ".tsx",
    ".vala",
}
XGETTEXT_ALERT_IGNORED_DIRS = {
    ".git",
    ".venv",
    "_build",
    "build",
    "dist",
    "locale",
    "locales",
    "node_modules",
    "venv",
}
XGETTEXT_ALERT_SCAN_LIMIT = 2000


def get_locales_parent(component: Component) -> Path | None:
    if not component.new_base:
        return None
    template = Path(component.new_base)
    parts = template.parts
    if "locales" not in parts:
        return None
    locales_index = parts.index("locales")
    if locales_index == 0:
        return Path(component.full_path)
    source_dir = Path(component.full_path).joinpath(*parts[:locales_index])
    return source_dir if source_dir.is_dir() else None


def is_publicly_accessible(component: Component) -> bool:
    return (
        component.project.access_control
        in {component.project.ACCESS_PUBLIC, component.project.ACCESS_PROTECTED}
        and not settings.REQUIRE_LOGIN
    )


class ChecklistAlert(BaseAlert):
    category = AlertCategory.COMMUNITY
    severity = AlertSeverity.WARNING
    dismissible = True
    template_name = "trans/alert/community.html"
    url = ""
    anchor = ""
    configure_permission = "component.edit"

    @classmethod
    def get_url(cls, component: Component) -> str:
        url = reverse(cls.url, kwargs={"path": component.get_url_path()})
        if cls.anchor:
            url = f"{url}#{cls.anchor}"
        return url

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        raise NotImplementedError

    @classmethod
    def check_component(cls, component: Component) -> bool | dict | None:
        if cls.is_relevant(component) and not cls.is_passing(component):
            return {}
        return False

    @classmethod
    def get_configure_permission_object(cls, component: Component):
        return component

    @classmethod
    def can_user_act_for(
        cls, user: User, component: Component, _details: dict[str, Any]
    ) -> bool:
        return bool(
            user.has_perm(
                cls.configure_permission,
                cls.get_configure_permission_object(component),
            )
        )

    def get_context(self, user: User) -> dict[str, Any]:
        result = super().get_context(user)
        alert_class = self.__class__
        component = self.instance.component
        configure_url = alert_class.get_url(component)
        doc_url = alert_class.get_doc_url(component, user)
        can_configure = (
            bool(configure_url)
            and configure_url != doc_url
            and user.has_perm(
                alert_class.configure_permission,
                alert_class.get_configure_permission_object(component),
            )
        )
        result["description"] = alert_class.get_description(component)
        result["configure_url"] = configure_url if can_configure else ""
        result["can_configure"] = can_configure
        return result


class RemoteRepositoryChecklistAlert(ChecklistAlert):
    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        return not component.is_repo_local and not component.is_repo_link


@register
class MissingRepositoryHook(RemoteRepositoryChecklistAlert):
    verbose = gettext_lazy(
        "Repository updates are pulled manually. Configure repository hooks to "
        "automate pulling changes into Weblate."
    )
    url = "settings"
    anchor = "vcs"

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        return {"details": details, "repo": component.repo}

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        return component.change_set.filter(action=ActionEvents.HOOK).exists()

    @classmethod
    def get_url(cls, component: Component) -> str:
        return cls.get_doc_url(component)

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("admin/continuous", "update-vcs", user=user)


@register
class MissingPushURL(RemoteRepositoryChecklistAlert):
    verbose = gettext_lazy(
        "Outbound translation delivery is manual. Configure a push URL or a "
        "pull or merge request integration to automate it."
    )
    url = "settings"
    anchor = "vcs"

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        return {"details": details, "repo": component.repo, "push": component.push}

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        return component.can_push()

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("admin/continuous", "push-changes", user=user)


class RepositoryErrorRecipients:
    """Check whether notified users can resolve repository errors of a component."""

    def __init__(self, component: Component) -> None:
        self.component = component
        self.users: dict[int, User] = {}
        self.repository_permissions: dict[int, bool] = {}

    def load_users(self, user_ids: set[int], targets: set[Component]) -> None:
        from weblate.accounts.models import Profile  # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import User  # ruff: ignore[import-outside-top-level]

        second_factors = any(target.project.enforced_2fa for target in targets)
        users = list(User.objects.filter(pk__in=user_ids - self.users.keys()))
        User.objects.prefetch_permissions(users, second_factors=second_factors)
        if second_factors and self.users:
            # Users loaded for the repository owner can now be checked in a
            # project enforcing 2FA
            loaded = list(self.users.values())
            prefetch_related_objects(loaded, "profile")
            Profile.prefetch_second_factors(
                user.profile
                for user in loaded
                if "second_factors" not in user.profile.__dict__
            )
        self.users.update((user.pk, user) for user in users)

    def can_maintain_repository(self, user: User) -> bool:
        # Linked components authorize repository operations on their owner
        if user.pk not in self.repository_permissions:
            self.repository_permissions[user.pk] = any(
                user.has_perm(permission, self.component)
                for permission in MergeFailure.repository_permissions
            )
        return self.repository_permissions[user.pk]

    def any_can_resolve(
        self, candidates: list[tuple[int, Notification, Component]]
    ) -> bool:
        if not candidates:
            return False
        targets = {target for _user_id, _handler, target in candidates}
        self.load_users(
            {user_id for user_id, _handler, _target in candidates},
            {self.component, *targets},
        )
        # Same as MergeFailure.can_user_act_for, with the repository
        # permissions checked once per user
        return any(
            handler.can_access_target(user, target.project, target)
            and (
                user.has_perm("component.edit", target)
                or self.can_maintain_repository(user)
            )
            for user_id, handler, target in candidates
            if (user := self.users.get(user_id)) is not None
        )


@register
class MissingRepositoryErrorNotifications(ChecklistAlert):
    verbose = gettext_lazy(
        "Nobody who can resolve repository errors receives notifications about "
        "them. Subscribe a maintainer to repository failure notifications."
    )

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        # Repository errors of linked components are reported on the main one
        return not component.is_repo_link

    @classmethod
    def can_user_act_for(
        cls, user: User, component: Component, details: dict[str, Any]
    ) -> bool:
        # Repository maintainers can fix this in their own notification settings
        return MergeFailure.can_user_act_for(user, component, details)

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        # Notifications import models, which import the alert registry.
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.notifications import (
            MergeFailureNotification,
            NewAlertNotificaton,
        )

        recipients = RepositoryErrorRecipients(component)
        alert_notification = NewAlertNotificaton([])
        if recipients.any_can_resolve(
            [
                (user_id, handler, target)
                for handler in (alert_notification, MergeFailureNotification([]))
                for user_id, target in cls.get_subscribers(handler, [component])
            ]
        ):
            return True

        # Repository failure alerts are also raised on linked components, and
        # their subscribers are notified there when they miss the main one.
        links = list(component.linked_children)
        return bool(links) and recipients.any_can_resolve(
            [
                (user_id, alert_notification, target)
                for user_id, target in cls.get_subscribers(alert_notification, links)
            ]
        )

    @staticmethod
    def get_subscribers(
        handler: Notification, targets: list[Component]
    ) -> Iterator[tuple[int, Component]]:
        """Yield IDs of users subscribed to the notification for each target."""
        project_targets: defaultdict[int, list[Component]] = defaultdict(list)
        for target in targets:
            project_targets[target.project_id].append(target)
        for components in project_targets.values():
            # Only the highest priority subscription of each user applies, so
            # keep the first matching row of each user and its position.
            general: dict[int, tuple[int, int]] = {}
            specific: defaultdict[int, dict[int, tuple[int, int]]] = defaultdict(dict)
            subscriptions = (
                handler.get_subscriptions_queryset(components[0].project)
                .filter(Q(component=None) | Q(component__in=components))
                .values_list("user_id", "component_id", "frequency")
            )
            for position, (user_id, component_id, frequency) in enumerate(
                subscriptions
            ):
                rows = general if component_id is None else specific[component_id]
                rows.setdefault(user_id, (position, frequency))
            for target in components:
                target_rows = specific.get(target.pk, {})
                for user_id in general.keys() | target_rows.keys():
                    _position, frequency = min(
                        row
                        for row in (general.get(user_id), target_rows.get(user_id))
                        if row is not None
                    )
                    if frequency != NotificationFrequency.FREQ_NONE:
                        yield user_id, target

    @classmethod
    def get_url(cls, component: Component) -> str:
        return f"{reverse('profile')}?notify_component={component.pk}#notifications"

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("user/profile", "notifications", user=user)

    def get_context(self, user: User) -> dict[str, Any]:
        result = super().get_context(user)
        component = self.instance.component
        can_configure = self.can_user_act_for(user, component, {})
        result["configure_url"] = self.get_url(component) if can_configure else ""
        result["can_configure"] = can_configure
        return result


@register
class MissingTranslationInstructions(ChecklistAlert):
    verbose = gettext_lazy("Define translation instructions to help translators.")
    configure_permission = "project.edit"
    project_wide = True
    template_name = ""

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        project = component.project
        return {
            "details": details,
            "access_control": project.access_control,
            "instructions": project.instructions,
        }

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        return is_publicly_accessible(component)

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        return bool(component.project.instructions)

    @classmethod
    def get_url(cls, component: Component) -> str:
        return reverse("settings", kwargs={"path": component.project.get_url_path()})

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("admin/projects", "project", user=user)

    @classmethod
    def get_configure_permission_object(cls, component: Component):
        return component.project


@register
class MissingScreenshots(ChecklistAlert):
    verbose = gettext_lazy("Improve source string screenshot coverage.")
    severity = AlertSeverity.INFO
    url = "screenshots"
    configure_permission = "screenshot.add"
    template_name = ""

    def __init__(self, instance, **_details: int) -> None:
        super().__init__(instance)

    def get_context(self, user: User) -> dict[str, Any]:
        result = super().get_context(user)
        if "with_screenshots" not in result or "without_screenshots" not in result:
            with_screenshots, without_screenshots = self.get_coverage(
                self.instance.component
            )
            result["with_screenshots"] = with_screenshots
            result["without_screenshots"] = without_screenshots
        return result

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        return not component.is_glossary

    @classmethod
    def get_coverage(cls, component: Component) -> tuple[int, int]:
        source_units = component.source_translation.unit_set
        with_screenshots = (
            source_units.filter(screenshots__isnull=False).distinct().count()
        )
        return with_screenshots, source_units.count() - with_screenshots

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        units_without_screenshots = list(
            component.source_translation.unit_set.filter(screenshots__isnull=True)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        return {
            "details": details,
            "units_without_screenshots": units_without_screenshots,
        }

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        _with_screenshots, without_screenshots = cls.get_coverage(component)
        return without_screenshots == 0

    @classmethod
    def check_component(cls, component: Component) -> bool | dict | None:
        if not cls.is_relevant(component):
            return False
        with_screenshots, without_screenshots = cls.get_coverage(component)
        if without_screenshots:
            return {
                "with_screenshots": with_screenshots,
                "without_screenshots": without_screenshots,
            }
        return False

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("admin/translating", "screenshots", user=user)


@register
class MissingTranslationFlags(ChecklistAlert):
    verbose = gettext_lazy("Use flags to indicate special strings in your translation.")
    severity = AlertSeverity.INFO
    url = "settings"
    anchor = "show"

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        flags = list(
            component.source_translation.unit_set.exclude(extra_flags="")
            .order_by("pk")
            .values_list("pk", "extra_flags")
        )
        return {
            "details": details,
            "check_flags": component.check_flags,
            "flags": flags,
        }

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        return (
            bool(component.check_flags)
            or component.source_translation.unit_set.exclude(extra_flags="").exists()
        )

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("admin/checks", "custom-checks", user=user)


@register
class MissingSafeHTMLFlag(ChecklistAlert):
    verbose = gettext_lazy(
        "Add safe-html or auto-safe-html flag to avoid dangerous HTML from translators for strings which are rendered as HTML."
    )
    severity = AlertSeverity.WARNING
    url = "settings"
    anchor = "show"

    @classmethod
    def can_user_act_for(
        cls, user: User, component: Component, details: dict[str, Any]
    ) -> bool:
        return super().can_user_act_for(user, component, details) or bool(
            user.has_perm("source.edit", component)
        )

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        units = list(
            component.source_translation.unit_set.filter(source__contains="<a ")
            .order_by("pk")
            .values_list("pk", "extra_flags")
        )
        return {
            "details": details,
            "check_flags": component.check_flags,
            "units": units,
        }

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        cache_key = f"alert:safe-html:{component.id}"
        result = cache.get(cache_key)
        if result is not None:
            return result
        result = component.source_translation.unit_set.filter(
            source__contains="<a "
        ).exists()
        cache.set(cache_key, result, 86400)
        return result

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        return (
            "safe-html" in component.check_flags
            or "auto-safe-html" in component.check_flags
            or component.source_translation.unit_set.filter(
                extra_flags__contains="safe-html"
            ).exists()
            or component.source_translation.unit_set.filter(
                extra_flags__contains="auto-safe-html"
            ).exists()
        )

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url("user/checks", "check-safe-html", user=user)


class AddonRecommendationAlert(ChecklistAlert):
    verbose = gettext_lazy("Recommended add-on")
    severity = AlertSeverity.INFO
    addon = ""
    url = "addons"

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        return {
            "details": details,
            "addons": sorted(component.addons_cache.names),
            "file_format": component.file_format,
            "new_base": component.new_base,
        }

    @classmethod
    def is_passing(cls, component: Component) -> bool:
        return cls.addon in component.addons_cache.names

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        if cls.addon not in ADDONS:
            return False
        addon = ADDONS[cls.addon]
        return addon.can_install(component=component)

    @classmethod
    def get_description(cls, _component: Component) -> StrOrPromise:
        return format_html(
            "{} {}<br />{}",
            gettext_lazy("Enable add-on:"),
            ADDONS[cls.addon].verbose,
            ADDONS[cls.addon].description,
        )

    @classmethod
    def get_doc_url(cls, _component: Component, user: User | None = None) -> str:
        return get_doc_url(
            "admin/addons", ADDONS[cls.addon].get_doc_anchor(), user=user
        )


@register
class RecommendedLanguageConsistencyAddon(AddonRecommendationAlert):
    addon = "weblate.consistency.languages"

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        if component.project.component_set.exclude(is_glossary=True).count() <= 1:
            return False
        return super().is_relevant(component)


@register
class RecommendedLinguasAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.linguas"


@register
class RecommendedConfigureAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.configure"


@register
class RecommendedCleanupAddon(AddonRecommendationAlert):
    addon = "weblate.cleanup.generic"


@register
class RecommendedGenerateMoAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.mo"

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        if not super().is_relevant(component):
            return False
        translations = component.translation_set.exclude(
            pk=component.source_translation.id
        )
        try:
            translation = translations[0]
        except IndexError:
            return False
        try:
            filename = translation.get_filename()
        except ValidationError:
            return False
        if filename is None or not filename.endswith(".po"):
            return False
        mofilename = f"{filename[:-3]}.mo"
        return os.path.exists(mofilename)


@register
class RecommendedXgettextAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.xgettext"

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        if not super().is_relevant(component):
            return False
        if not component.new_base or Path(component.new_base).stem in {
            "django",
            "djangojs",
            "docs",
        }:
            return False

        scanned = 0
        for _root, dirs, files in os.walk(component.full_path):
            dirs[:] = [name for name in dirs if name not in XGETTEXT_ALERT_IGNORED_DIRS]
            for filename in files:
                scanned += 1
                if scanned > XGETTEXT_ALERT_SCAN_LIMIT:
                    return False
                if os.path.splitext(filename)[1] in XGETTEXT_ALERT_SUFFIXES:
                    return True
        return False


@register
class RecommendedMesonAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.meson"


@register
class RecommendedDjangoAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.django"

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        if not component.new_base:
            return False
        return super().is_relevant(component) and Path(component.new_base).stem in {
            "django",
            "djangojs",
        }


@register
class RecommendedSphinxAddon(AddonRecommendationAlert):
    addon = "weblate.gettext.sphinx"

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        if not super().is_relevant(component):
            return False
        if not component.new_base:
            return False
        if Path(component.new_base).stem != "docs":
            return False
        source_dir = get_locales_parent(component)
        if source_dir is None:
            return False
        if not (source_dir / "conf.py").exists():
            return False

        scanned = 0
        for _root, dirs, files in os.walk(source_dir):
            dirs[:] = [name for name in dirs if name not in XGETTEXT_ALERT_IGNORED_DIRS]
            for filename in files:
                scanned += 1
                if scanned > XGETTEXT_ALERT_SCAN_LIMIT:
                    return False
                if filename.endswith(".rst"):
                    return True
        return False


@register
class RecommendedAIEvaluationAddon(AddonRecommendationAlert):
    addon = "weblate.ai.quality"

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        from weblate.addons.ai import available_evaluation_services  # ruff: ignore[import-outside-top-level]

        return (
            not component.is_glossary
            and super().is_relevant(component)
            and bool(
                available_evaluation_services(
                    component.project.get_machinery_settings()
                )
            )
        )

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        from weblate.addons.ai import available_evaluation_services  # ruff: ignore[import-outside-top-level]

        return {
            **super().get_dismissal_context(component, details),
            "services": sorted(
                available_evaluation_services(
                    component.project.get_machinery_settings()
                )
            ),
        }
