# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Creating components for branches reported by GitHub App webhooks."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import CharField, F, Q, Value
from django.db.models.functions import Concat

from weblate.addons.events import (
    AddonActivityLogReason,
    AddonActivityLogStatus,
    AddonEventOutcome,
)
from weblate.addons.models import branch_repository_scope
from weblate.trans.component_copy import copy_component_addons
from weblate.trans.component_creation import (
    branch_component_settings,
    build_branch_component,
)
from weblate.trans.defines import BRANCH_LENGTH, COMPONENT_NAME_LENGTH
from weblate.trans.hooks.repository import parse_repo_url
from weblate.trans.models import Component, ComponentList, Project
from weblate.utils.data import data_path
from weblate.utils.errors import report_error
from weblate.utils.files import get_repo_temp_dir
from weblate.utils.lock import AdvisoryLock
from weblate.utils.regex import regex_match
from weblate.vcs.git import GitMergeRequestBase
from weblate.vcs.github import GitHubInstallation, get_github_repository_identity
from weblate.vcs.params import CreateMergeRequest

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from weblate.addons.discovery import BranchDiscoveryAddon
    from weblate.auth.models import User
    from weblate.vcs.git import GitRepository

# VCS backends which report pushed branches through webhooks
BRANCH_DISCOVERY_VCS = ["github-app"]


def is_branch_discovery_source(component: Component) -> bool:
    """Check whether a component can serve as a branch discovery source."""
    return component.vcs in BRANCH_DISCOVERY_VCS and not component.is_repo_link


def is_branch_excluded(project: Project, branch: str) -> bool:
    """Check the project branch exclusion pattern."""
    if not project.branch_discovery_exclude:
        return False
    try:
        return regex_match(project.branch_discovery_exclude, branch) is not None
    except TimeoutError:
        report_error("Branch discovery exclusion regex timed out", project=project)
        return True


def repository_identity(url: str) -> tuple[str, str] | tuple[str, str, str, int] | str:
    identity = get_github_repository_identity(url)
    parsed = parse_repo_url(url)
    if identity is None or parsed is None:
        return url
    identity = (identity[0], identity[1].casefold())
    # A nonstandard port can identify a different service on the same host.
    if parsed.hostname:
        defaults = {"git": 9418, "http": 80, "https": 443, "ssh": 22}
        try:
            port = parsed.port
        except ValueError:
            return url
        if port is not None and port != defaults.get(parsed.scheme):
            return (*identity, parsed.scheme, port)
    return identity


def is_outgoing_branch(owner: Component, repo: str, branch: str) -> bool:
    if (owner.push_branch or owner.branch) != branch:
        return False
    if not owner.push_branch:
        if not owner.can_push():
            return False
        if issubclass(
            owner.repository_class, GitMergeRequestBase
        ) and CreateMergeRequest.get_value(owner.vcs_params):
            return False
    return repository_identity(owner.push or owner.repo) == repository_identity(repo)


def is_pushed_branch(repo: str, branch: str) -> bool:
    owners = Component.objects.filter(
        Q(push_branch=branch) | Q(push_branch="", branch=branch),
        linked_component__isnull=True,
    ).only(
        "vcs",
        "vcs_params",
        "branch",
        "push_branch",
        "repo",
        "push",
        "linked_component_id",
    )
    return any(is_outgoing_branch(owner, repo, branch) for owner in owners.iterator())


def matches_discovery_branch(source: Component, branch: str) -> bool:
    return (
        0 < len(branch) <= BRANCH_LENGTH
        and "\0" not in branch
        and not branch.startswith("weblate-")
        and branch != source.branch
        and not is_outgoing_branch(source, source.repo, branch)
        and not is_branch_excluded(source.project, branch)
    )


def project_discovery_sources(
    components: QuerySet[Component], repo: str, branch: str
) -> list[Component]:
    """Select eligible project sources together for one signed push."""
    candidates = (
        components.filter(
            project__enable_hooks=True,
            project__branch_discovery_component=F("pk"),
            vcs__in=BRANCH_DISCOVERY_VCS,
            linked_component__isnull=True,
        )
        .exclude(
            project_id__in=Component.objects.filter(repo=repo, branch=branch).values(
                "project_id"
            )
        )
        .select_related("project")
    )
    sources = [
        source for source in candidates if matches_discovery_branch(source, branch)
    ]
    return sources if sources and not is_pushed_branch(repo, branch) else []


def already_translated_or_outgoing(
    source: Component, branch: str, *, same_filemask: bool
) -> bool:
    upstream = repository_identity(source.repo)
    translations = source.project.component_set.filter(
        Q(linked_component__isnull=True, branch=branch)
        | Q(linked_component__branch=branch)
    )
    if same_filemask:
        translations = translations.filter(filemask=source.filemask)
    return any(
        repository_identity(owner or repo) == upstream
        for repo, owner in translations.values_list("repo", "linked_component__repo")
    ) or is_pushed_branch(source.repo, branch)


def check_target_name(target: Component) -> None:
    target.clean_unique_together()
    if not CreateMergeRequest.get_value(target.vcs_params):
        return
    # Projects can push to the same upstream branch.
    branch = GitMergeRequestBase.get_component_fork_branch_name(target)
    upstream = repository_identity(target.repo)
    owners = Component.objects.filter(linked_component=None)
    siblings = (
        owners.filter(vcs="github-app")
        .alias(
            pr_branch=Concat(
                Value("weblate-"),
                "project__slug",
                Value("-"),
                "slug",
                output_field=CharField(),
            )
        )
        .filter(pr_branch=branch)
        .values_list("repo", "vcs_params")
    )
    destinations = owners.filter(
        Q(push_branch=branch) | Q(push_branch="", branch=branch)
    ).values_list("repo", "push")
    if any(
        repository_identity(repo) == upstream and CreateMergeRequest.get_value(params)
        for repo, params in siblings
    ) or any(
        repository_identity(push or repo) == upstream for repo, push in destinations
    ):
        msg = "The pull request branch is already in use."
        raise ValidationError(msg)


def make_component_names_unique(target: Component, source: Component) -> None:
    name, slug = target.name, target.slug
    digest = sha256(f"{source.pk}:{target.branch}".encode()).hexdigest()[:8]
    attempt = 0
    while True:
        try:
            check_target_name(target)
        except ValidationError:
            suffix = digest if attempt == 0 else f"{digest}-{attempt}"
            length = COMPONENT_NAME_LENGTH - len(suffix) - 1
            target.name = f"{name[:length]} {suffix}"
            target.slug = f"{slug[:length].rstrip('-')}-{suffix}"
            target.invalidate_path_cache()
            target.__dict__.pop("full_slug", None)
            attempt += 1
        else:
            return


@dataclass
class BranchDiscovery:
    """Validate a branch outside the transaction and publish it under its original authorization."""

    user: User
    addon: BranchDiscoveryAddon | None = None

    def accepts(self, source: Component, branch: str) -> bool:
        if not source.project.enable_hooks or not is_branch_discovery_source(source):
            return False
        if self.addon is not None:
            return self.addon.matches_branch(source, branch)
        return (
            source.project.branch_discovery_component_id == source.pk
            and matches_discovery_branch(source, branch)
        )

    def discover(
        self, component: Component, scope: str, branch: str, *, connection_id: int
    ) -> AddonEventOutcome:
        if (
            not self.accepts(component, branch)
            or branch_repository_scope(component) != scope
        ):
            return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
        if already_translated_or_outgoing(
            component, branch, same_filemask=self.addon is not None
        ):
            return AddonEventOutcome.skipped(AddonActivityLogReason.NO_RELEVANT_CHANGES)
        repository = cast("GitRepository", component.repository)
        if not repository.has_remote_branch(branch, timeout=15):
            return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)

        staging_root = get_repo_temp_dir(
            Path(component.full_path).parent, data_path("vcs")
        )
        with TemporaryDirectory(prefix=".branch-", dir=staging_root) as temporary:
            checkout = Path(temporary) / "checkout"
            try:
                target = build_branch_component(component, branch=branch)
                target.validate_new_checkout(str(checkout))
                return self.publish(
                    component, target, scope, checkout, connection_id=connection_id
                )
            except ValidationError:
                if already_translated_or_outgoing(
                    component, branch, same_filemask=self.addon is not None
                ):
                    return AddonEventOutcome.skipped(
                        AddonActivityLogReason.NO_RELEVANT_CHANGES
                    )
                return AddonEventOutcome.error(
                    result=f"Could not validate the component settings for branch {branch}."
                )

    def lock_source(self, source: Component, branch: str) -> Component | None:
        # Component settings changes can also clear the project's discovery source.
        current = (
            Component.objects.select_for_update()
            .filter(pk=source.pk, project_id=source.project_id)
            .first()
        )
        if current is None or not is_branch_discovery_source(current):
            return None
        # Either opt-in can create a component in this project's naming namespace.
        project = (
            Project.objects.select_for_update(no_key=True)
            .filter(pk=current.project_id, enable_hooks=True)
            .first()
        )
        if project is None or project.workspace_id != source.project.workspace_id:
            return None
        current.project = project
        if self.addon is None:
            return current if self.accepts(current, branch) else None
        storage = (
            self.addon.installations()
            .select_for_update(of=("self",), no_key=True)
            .filter(pk=self.addon.instance.pk, component=current)
            .first()
        )
        if storage is None or not storage.addon.matches_branch(current, branch):
            return None
        return current

    def publish(
        self,
        source: Component,
        target: Component,
        scope: str,
        checkout: Path,
        *,
        connection_id: int,
    ) -> AddonEventOutcome:
        moved_paths: list[tuple[str, str]] = []
        with target.atomic_path_change(moved_paths):
            # Lock the connection before the template, as removal does.
            identity = get_github_repository_identity(source.repo)
            if (
                identity is None
                or source.project.workspace_id is None
                or not GitHubInstallation.objects.select_for_update()
                .filter(
                    pk=connection_id,
                    workspace_id=source.project.workspace_id,
                    hostname=identity[0],
                    repositories__contains=[{"full_name": identity[1]}],
                    enabled=True,
                )
                .exists()
            ):
                return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
            current = self.lock_source(source, target.branch)
            if (
                current is None
                or branch_repository_scope(current) != scope
                or current.full_slug != source.full_slug
                or branch_component_settings(current)
                != branch_component_settings(source)
            ):
                return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
            if already_translated_or_outgoing(
                current, target.branch, same_filemask=self.addon is not None
            ):
                return AddonEventOutcome.skipped(
                    AddonActivityLogReason.NO_RELEVANT_CHANGES
                )

            if (
                "weblate.billing" in settings.INSTALLED_APPS
                and current.project.workspace_id
            ):
                from weblate.billing.models import Billing  # ruff: ignore[import-outside-top-level]

                try:
                    Billing.objects.lock_component_creation(
                        current.project.workspace_id
                    )
                except ValidationError:
                    return AddonEventOutcome.error(
                        result="Workspace billing does not allow component creation."
                    )

            if CreateMergeRequest.get_value(target.vcs_params):
                # Separate connections can create branches on the same upstream.
                AdvisoryLock(
                    f"branch-discovery:{identity[0]}:{identity[1].casefold()}",
                    scope="branch-discovery",
                ).acquire_transaction()
            make_component_names_unique(target, current)
            target.validate_constraints()
            final_path = Path(target.full_path)
            try:
                final_path.mkdir()
            except FileExistsError:
                return AddonEventOutcome.error(
                    result="Component checkout path already exists."
                )
            try:
                checkout.rename(final_path)
            except OSError:
                final_path.rmdir()
                raise
            moved_paths.append((str(checkout), str(final_path)))
            target.save(force_insert=True, defer_after_save=True)
            target.post_create(
                self.user, origin="branch" if self.addon else "branch-discovery"
            )
            copy_component_addons(
                target, current, same_project_only=True, acting_user=self.user
            )
            for component_list in ComponentList.objects.filter(
                components=current, autocomponentlist__isnull=True
            ):
                component_list.components.add(target)
        return AddonEventOutcome(
            AddonActivityLogStatus.SUCCESS,
            result={"component": target.full_slug, "branch": target.branch},
        )
