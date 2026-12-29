# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from django.utils.translation import gettext_lazy

from weblate.addons.base import BaseAddon
from weblate.addons.events import (
    AddonActivityLogReason,
    AddonEvent,
    AddonEventOutcome,
)
from weblate.addons.forms import DiscoveryForm
from weblate.addons.models import AddonActivityLog
from weblate.trans.discovery import ComponentDiscovery

DISCOVERY_LIMIT_ERROR = "Component discovery stopped after exceeding resource limits."
DISCOVERY_TEMPLATE_ERROR = (
    "Component discovery stopped because a template could not be rendered."
)
DISCOVERY_SCAN_ERROR = "Component file format discovery failed."


def finalize_deferred_discovery_log(
    activity_log_id: int | None,
    discovery: ComponentDiscovery | None,
    error: Exception | None = None,
) -> None:
    if activity_log_id is None:
        return
    activity_log = AddonActivityLog.objects.filter(pk=activity_log_id).first()
    if activity_log is None:
        return
    result: object | None = None
    status = AddonActivityLog.Status.SUCCESS
    reason = None
    if error is not None:
        result = str(error)
        status = AddonActivityLog.Status.ERROR
        reason = AddonActivityLogReason.EXECUTION_FAILED
    elif discovery is not None:
        if discovery.limit_exceeded:
            result = DISCOVERY_LIMIT_ERROR
        elif discovery.template_error:
            result = DISCOVERY_TEMPLATE_ERROR
        elif discovery.scan_error:
            result = DISCOVERY_SCAN_ERROR
        if result is not None:
            status = AddonActivityLog.Status.ERROR
            reason = AddonActivityLogReason.EXECUTION_FAILED
    activity_log.update_activity(result, status=status, reason=reason)
    activity_log.save(update_fields=["details", "status"])


if TYPE_CHECKING:
    from weblate.addons.forms import BaseAddonForm
    from weblate.auth.models import User
    from weblate.trans.models import Component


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
            remove=self.instance.configuration.get("remove"),
            background=True,
            activity_log_id=activity_log_id,
        )
        if discovery.category_writes_scheduled is True:
            return AddonEventOutcome.pending()
        if discovery.limit_exceeded:
            return AddonEventOutcome.error(result=DISCOVERY_LIMIT_ERROR)
        if discovery.template_error:
            return AddonEventOutcome.error(result=DISCOVERY_TEMPLATE_ERROR)
        if discovery.scan_error:
            return AddonEventOutcome.error(result=DISCOVERY_SCAN_ERROR)
        return None

    def get_settings_form(self, user: User | None, **kwargs) -> BaseAddonForm | None:
        """Return configuration form for this addon."""
        if "data" not in kwargs:
            kwargs["data"] = self.instance.configuration
            kwargs["data"]["confirm"] = False
        return super().get_settings_form(user, **kwargs)

    def get_discovery(self, component: Component) -> ComponentDiscovery:
        return ComponentDiscovery(
            component,
            user=self.user,
            **ComponentDiscovery.extract_kwargs(self.instance.configuration),
        )
