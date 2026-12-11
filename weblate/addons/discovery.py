# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, ClassVar, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import CharField, Q, Value
from django.db.models.functions import Concat
from django.utils.text import slugify
from django.utils.translation import gettext_lazy

from weblate.addons.base import BaseAddon
from weblate.addons.events import (
    AddonActivityLogReason,
    AddonActivityLogStatus,
    AddonEvent,
    AddonEventOutcome,
)
from weblate.addons.forms import BranchDiscoveryForm, DiscoveryForm
from weblate.addons.models import ADDONS, Addon, branch_repository_scope
from weblate.trans.branch_discovery import get_branch_discovery_lock
from weblate.trans.component_creation import (
    branch_component_settings,
    build_branch_component,
)
from weblate.trans.defines import COMPONENT_NAME_LENGTH
from weblate.trans.discovery import ComponentDiscovery
from weblate.trans.hooks.repository import parse_repo_url
from weblate.trans.models import Component
from weblate.utils.data import data_path
from weblate.utils.files import get_repo_temp_dir
from weblate.utils.hash import calculate_checksum
from weblate.utils.lock import AdvisoryLock
from weblate.vcs.git import GitMergeRequestBase
from weblate.vcs.github import GitHubInstallation, get_github_repository_identity
from weblate.vcs.params import CreateMergeRequest

DISCOVERY_LIMIT_ERROR = "Component discovery stopped after exceeding resource limits."
DISCOVERY_TEMPLATE_ERROR = (
    "Component discovery stopped because a template could not be rendered."
)

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from weblate.addons.base import CompatDict
    from weblate.addons.forms import BaseAddonForm
    from weblate.auth.models import User
    from weblate.vcs.git import GitRepository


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
    version_added = "2026.12.2"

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
            branch != component.branch
            and not self.is_outgoing_branch(component, component.repo, branch)
            and not branch.startswith("weblate-")
            and fnmatchcase(branch, configuration.get("match", ""))
            and not any(
                fnmatchcase(branch, pattern.strip())
                for pattern in configuration.get("exclude", "").splitlines()
                if pattern.strip()
            )
        )

    @staticmethod
    def is_outgoing_branch(owner: Component, repo: str, branch: str) -> bool:
        if owner.push_branch:
            return owner.push_branch == branch and (
                repository_identity(owner.push or owner.repo)
                == repository_identity(repo)
            )
        return bool(
            owner.push
            and owner.branch == branch
            and repository_identity(owner.push) == repository_identity(repo)
            and repository_identity(owner.repo) != repository_identity(repo)
        )

    @classmethod
    def already_translated_or_outgoing(cls, source: Component, branch: str) -> bool:
        upstream = repository_identity(source.repo)
        translations = source.project.component_set.filter(
            Q(linked_component__isnull=True, branch=branch)
            | Q(linked_component__branch=branch),
            filemask=source.filemask,
        ).values_list("repo", "linked_component__repo")
        if any(
            repository_identity(owner or repo) == upstream
            for repo, owner in translations
        ):
            return True
        destinations = Component.objects.filter(
            Q(push_branch=branch) | (Q(branch=branch, push_branch="") & ~Q(push="")),
            linked_component__isnull=True,
        ).only("branch", "push_branch", "repo", "push")
        return any(
            cls.is_outgoing_branch(owner, source.repo, branch)
            for owner in destinations.iterator()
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

    @staticmethod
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
            repository_identity(repo) == upstream
            and CreateMergeRequest.get_value(params)
            for repo, params in siblings
        ) or any(
            repository_identity(push or repo) == upstream for repo, push in destinations
        ):
            msg = "The pull request branch is already in use."
            raise ValidationError(msg)

    @classmethod
    def resolve_name_collision(cls, target: Component, suffix: str) -> None:
        try:
            cls.check_target_name(target)
        except ValidationError:
            target.name = (
                f"{target.name[: COMPONENT_NAME_LENGTH - len(suffix) - 3]} ({suffix})"
            )
            target.slug = (
                f"{target.slug[: COMPONENT_NAME_LENGTH - len(suffix) - 1]}-{suffix}"
            )
            target.invalidate_path_cache()
            target.__dict__.pop("full_slug", None)
            cls.check_target_name(target)

    @staticmethod
    def build_target(component: Component, branch: str) -> Component:
        name = f"{component.name} ({branch})"[:COMPONENT_NAME_LENGTH]
        slug = slugify(f"{component.slug}-{branch.replace('/', '-')}")[
            :COMPONENT_NAME_LENGTH
        ]
        return build_branch_component(component, branch=branch, name=name, slug=slug)

    def discover(
        self, component: Component, scope: str, branch: str, *, connection_id: int
    ) -> AddonEventOutcome:
        if self.already_translated_or_outgoing(component, branch):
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
                target = self.build_target(component, branch)
                target.validate_new_checkout(str(checkout))
                return self.publish(
                    component, target, scope, checkout, connection_id=connection_id
                )
            except ValidationError:
                if self.already_translated_or_outgoing(component, branch):
                    return AddonEventOutcome.skipped(
                        AddonActivityLogReason.NO_RELEVANT_CHANGES
                    )
                return AddonEventOutcome.error(
                    result=f"Could not validate the component settings for branch {branch}."
                )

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
            # A project discovery task can be processing the same push.
            get_branch_discovery_lock(source.project).acquire_transaction()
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
            storage = (
                self.installations()
                .select_for_update(
                    of=("self", "component", "component__project"), no_key=True
                )
                .filter(pk=self.instance.pk)
                .first()
            )
            if storage is None or storage.component is None:
                return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
            current = storage.component
            if (
                branch_repository_scope(current) != scope
                or current.full_slug != source.full_slug
                or branch_component_settings(current)
                != branch_component_settings(source)
                or not storage.addon.matches_branch(current, target.branch)
            ):
                return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
            if self.already_translated_or_outgoing(current, target.branch):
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
            self.resolve_name_collision(
                target, calculate_checksum(current.full_slug, "/", target.branch)
            )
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
            target.post_create(self.user, origin="branch")
        return AddonEventOutcome(
            AddonActivityLogStatus.SUCCESS,
            result={"component": target.full_slug, "branch": target.branch},
        )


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
