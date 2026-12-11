# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from collections import defaultdict
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit, urlunsplit

from django import forms
from django.core.exceptions import ValidationError
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.translation import gettext, gettext_lazy

from weblate.auth.models import validate_component_deletion
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Component
from weblate.trans.models.audit import log_setting_changes
from weblate.trans.removal import component_removal_scope
from weblate.trans.tasks import component_removal
from weblate.utils.validators import validate_repo_url
from weblate.vcs.git import GithubRepository
from weblate.vcs.models import VCS_REGISTRY
from weblate.vcs.params import CreateMergeRequest, strip_unused_vcs_params

if TYPE_CHECKING:
    from django.http import QueryDict

    from weblate.auth.models import User
    from weblate.vcs.github import GitHubInstallation


class InstallationRemovalForm(forms.Form):
    action = forms.ChoiceField(
        label=gettext_lazy("What should happen to the affected components?"),
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )

    def __init__(
        self,
        installation: GitHubInstallation,
        user: User,
        data: QueryDict | None = None,
    ) -> None:
        super().__init__(data)
        self.components = installation.affected_components()
        self.linked = list(
            Component.objects.filter(linked_component__in=self.components)
            .select_related("project")
            .order_by("pk")
        )
        self.can_edit = all(user.has_perm("component.edit", c) for c in self.components)
        self.can_remove = self.can_edit and all(
            user.has_perm(c.remove_permission, c) for c in self.linked
        )
        choices = []
        if self.can_edit and self.components:
            if VCS_REGISTRY.get("git"):
                choices.append(("git", gettext("Migrate to Git")))
            host = urlsplit(installation.api_base).netloc
            credentials = GithubRepository.get_credentials_configuration().get(host, {})
            if (
                VCS_REGISTRY.get("github")
                and credentials.get("username")
                and credentials.get("token")
            ):
                choices.append(("github", gettext("Migrate to GitHub legacy")))
            if self.can_remove:
                choices.append(
                    (
                        "remove",
                        gettext(
                            "Permanently remove the components and their translations"
                        ),
                    )
                )
        if self.components:
            field = cast("forms.ChoiceField", self.fields["action"])
            field.choices = choices
        else:
            del self.fields["action"]
        self.preview = salted_hmac(
            "weblate.github-installation-removal",
            json.dumps(
                (
                    user.pk,
                    installation.pk,
                    installation.installation_id,
                    str(installation.workspace_id),
                    installation.hostname,
                    component_removal_scope([*self.components, *self.linked]),
                )
            ),
        ).hexdigest()

    def clean(self) -> dict:
        data = super().clean() or {}
        # Components can change during identity verification.
        preview = self.data.get("preview", "")
        if (
            self.components or preview or self.data.get("action")
        ) and not constant_time_compare(preview, self.preview):
            raise ValidationError(
                gettext(
                    "The affected components have changed. Review the removal again."
                )
            )
        return data

    def apply(self, user: User) -> None:
        """Apply the choice within the removal transaction."""
        action = self.cleaned_data.get("action")
        if action == "remove":
            validate_component_deletion(c.pk for c in (*self.components, *self.linked))
            linked_by_owner = defaultdict(list)
            for child in self.linked:
                linked_by_owner[child.linked_component_id].append(child)
            for component in self.components:
                component_removal.delay_on_commit(
                    component.pk,
                    user.pk,
                    expected_scope=component_removal_scope(
                        [component, *linked_by_owner[component.pk]]
                    ),
                )
        elif action:
            for source in self.components:
                _migrate_component(source, action, user)


def _migrate_component(source: Component, action: str, user: User) -> None:
    with source.locked_for_update(
        project_boundary_ids={source.project_id}
    ) as component:
        if (
            component.repo != source.repo
            or component.vcs != source.vcs
            or component.project_id != source.project_id
            or component.project.workspace_id != source.project.workspace_id
            or not user.has_perm("component.edit", component)
        ):
            raise ValidationError(
                gettext(
                    "The affected components have changed. Review the removal again."
                )
            )
        component.vcs = action
        component.vcs_params = strip_unused_vcs_params(action, component.vcs_params)
        component.push = ""
        component.push_branch = ""
        if action == "github" and not CreateMergeRequest.get_value(
            component.vcs_params
        ):
            # Legacy direct pushes need a writable URL.
            repo = urlsplit(component.repo)
            component.push = urlunsplit(
                ("ssh", f"git@{repo.hostname}", repo.path, "", "")
            )
            validate_repo_url(component.push)
        component.clean_vcs_params()
        component.save(
            update_fields=("vcs", "vcs_params", "push", "push_branch"),
            defer_after_save=True,
        )
        log_setting_changes(
            component, source, ("vcs",), ActionEvents.COMPONENT_SETTING_CHANGE, user
        )
