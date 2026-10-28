# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Creating components for branches reported by GitHub App webhooks."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.exceptions import ValidationError

from weblate.trans.defines import COMPONENT_NAME_LENGTH
from weblate.trans.models import Component
from weblate.utils.errors import report_error
from weblate.utils.lock import LockScope, WeblateLock
from weblate.utils.regex import regex_match

if TYPE_CHECKING:
    from weblate.trans.models import Project

# VCS backends which report pushed branches through webhooks
BRANCH_DISCOVERY_VCS = ["github-app"]


def is_branch_discovery_source(component: Component) -> bool:
    """Check whether a component can serve as a branch discovery source."""
    return component.vcs in BRANCH_DISCOVERY_VCS and not component.is_repo_link


def get_branch_discovery_lock(project: Project) -> WeblateLock:
    """Serialize branch discovery in a project without locking project rows."""
    return WeblateLock(
        scope=LockScope.PROJECT_BRANCH_DISCOVERY,
        key=project.pk,
        timeout=5,
        origin=project.full_slug,
    )


def get_weblate_push_branches(repo: str) -> set[str]:
    """
    Return branches Weblate itself pushes to in the repository.

    Pushes to these branches come from Weblate and must not create components.
    """
    result: set[str] = set()
    for slug, project_slug, push_branch in Component.objects.filter(
        repo=repo
    ).values_list("slug", "project__slug", "push_branch"):
        # Matches GitMergeRequestBase.get_fork_branch_name()
        result.add(f"weblate-{project_slug}-{slug}")
        if push_branch:
            result.add(push_branch)
    return result


def is_branch_excluded(project: Project, branch: str) -> bool:
    """Check the project branch exclusion pattern."""
    if not project.branch_discovery_exclude:
        return False
    try:
        return regex_match(project.branch_discovery_exclude, branch) is not None
    except TimeoutError:
        report_error("Branch discovery exclusion regex timed out", project=project)
        return True


def is_billing_valid(project: Project) -> bool:
    """Check that a project billing, if any, allows creating components."""
    if "weblate.billing" not in settings.INSTALLED_APPS or project.workspace is None:
        return True
    # ruff: ignore[import-outside-top-level]
    from weblate.billing.models import Billing

    billings = Billing.objects.filter(workspace_id=project.workspace_id)
    return not billings.exists() or billings.get_valid().exists()


def should_discover_branch(source: Component, branch: str) -> bool:
    """Check whether a pushed branch should get a component from the source."""
    project = source.project
    return (
        project.enable_hooks
        and project.branch_discovery_component_id == source.pk
        and is_branch_discovery_source(source)
        and not is_branch_excluded(project, branch)
        and branch not in get_weblate_push_branches(source.repo)
        and not Component.objects.filter(
            project=project, repo=source.repo, branch=branch
        ).exists()
    )


def make_component_names_unique(
    component: Component, source_component: Component
) -> None:
    """Avoid component and category name conflicts at the destination level."""
    name, slug = component.name, component.slug
    digest = sha256(f"{source_component.pk}:{component.branch}".encode()).hexdigest()[
        :8
    ]
    attempt = 0
    while True:
        try:
            component.clean_unique_together()
        except ValidationError:
            suffix = digest if attempt == 0 else f"{digest}-{attempt}"
            prefix_length = COMPONENT_NAME_LENGTH - len(suffix) - 1
            component.name = f"{name[:prefix_length]} {suffix}"
            component.slug = f"{slug[:prefix_length].rstrip('-')}-{suffix}"
            attempt += 1
        else:
            return
