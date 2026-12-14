# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, ClassVar

from django.utils.translation import gettext_lazy

from weblate.addons.base import BaseAddon
from weblate.addons.events import (
    AddonEvent,
    AddonEventOutcome,
)
from weblate.addons.forms import BranchDiscoveryForm, DiscoveryForm
from weblate.addons.models import ADDONS, Addon, branch_repository_scope
from weblate.trans.branch_discovery import matches_discovery_branch
from weblate.trans.discovery import ComponentDiscovery

DISCOVERY_LIMIT_ERROR = "Component discovery stopped after exceeding resource limits."
DISCOVERY_TEMPLATE_ERROR = (
    "Component discovery stopped because a template could not be rendered."
)

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from weblate.addons.base import CompatDict
    from weblate.addons.forms import BaseAddonForm
    from weblate.auth.models import User
    from weblate.trans.models import Component


class BranchDiscoveryAddon(BaseAddon):
    events: ClassVar[set[AddonEvent]] = {AddonEvent.EVENT_BRANCH_CREATE}
    name = "weblate.discovery.branch"
    verbose = gettext_lazy("GitHub branch discovery")
    description = gettext_lazy(
        "Create a component from this component's settings when the registered GitHub App reports a matching new branch."
    )
    settings_form = BranchDiscoveryForm
    compat: ClassVar[CompatDict] = {"vcs": {"github-app"}}
    icon = "magnify.svg"
    repo_scope = True
    needs_component = True
    run_on_configuration = False
    user_name = "branch-discovery"
    user_verbose = "Branch discovery add-on"
    version_added = "2027.1.0"

    @classmethod
    def installations(cls) -> QuerySet[Addon]:
        if cls.name not in ADDONS:
            return Addon.objects.none()
        return Addon.objects.select_related("component__project").filter(
            name=cls.name,
            event__event=AddonEvent.EVENT_BRANCH_CREATE,
            component__vcs__in=cls.compat["vcs"],
            component__linked_component__isnull=True,
            component__project__enable_hooks=True,
        )

    def matches_branch(self, component: Component, branch: str) -> bool:
        configuration = self.instance.configuration
        return (
            matches_discovery_branch(component, branch)
            and fnmatchcase(branch, configuration.get("match", ""))
            and not any(
                fnmatchcase(branch, pattern.strip())
                for pattern in configuration.get("exclude", "").splitlines()
                if pattern.strip()
            )
        )

    def branch_create(
        self,
        component: Component,
        branch: str,
        *,
        connection_id: int,
        activity_log_id: int | None = None,
    ) -> AddonEventOutcome:
        from weblate.addons.tasks import discover_branch  # ruff: ignore[import-outside-top-level]

        discover_branch.delay_on_commit(
            self.instance.pk,
            branch_repository_scope(component),
            branch,
            activity_log_id,
            connection_id=connection_id,
        )
        return AddonEventOutcome.pending()


class DiscoveryAddon(BaseAddon):
    events: ClassVar[set[AddonEvent]] = {
        AddonEvent.EVENT_POST_UPDATE,
    }
    name = "weblate.discovery.discovery"
    verbose = gettext_lazy("Component discovery")
    description = gettext_lazy(
        "Automatically adds or removes project components based on file changes "
        "in the version control system."
    )
    settings_form = DiscoveryForm
    multiple = True
    icon = "magnify.svg"
    repo_scope = True
    needs_component = True
    trigger_update = True
    user_name = "discovery"
    user_verbose = "Component discovery add-on"

    def post_update(
        self,
        component: Component,
        previous_head: str,
        skip_push: bool,
        changed_files: list[str],
        parse_after_update: bool = False,
        activity_log_id: int | None = None,
    ) -> AddonEventOutcome | None:
        discovery = self.get_discovery(component)
        discovery.perform(
            remove=self.instance.configuration.get("remove"), background=True
        )
        if discovery.limit_exceeded:
            return AddonEventOutcome.error(result=DISCOVERY_LIMIT_ERROR)
        if discovery.template_error:
            return AddonEventOutcome.error(result=DISCOVERY_TEMPLATE_ERROR)
        return None

    def get_settings_form(self, user: User | None, **kwargs) -> BaseAddonForm | None:
        """Return configuration form for this addon."""
        if "data" not in kwargs:
            kwargs["data"] = self.instance.configuration
            kwargs["data"]["confirm"] = False
        return super().get_settings_form(user, **kwargs)

    def get_discovery(self, component: Component) -> ComponentDiscovery:
        # Handle old settings which did not have this set
        if "new_base_template" not in self.instance.configuration:
            self.instance.configuration["new_base_template"] = ""
        if "intermediate_template" not in self.instance.configuration:
            self.instance.configuration["intermediate_template"] = ""
        if "filemask_template" not in self.instance.configuration:
            self.instance.configuration["filemask_template"] = ""
        return ComponentDiscovery(
            component,
            user=self.user,
            **ComponentDiscovery.extract_kwargs(self.instance.configuration),
        )
