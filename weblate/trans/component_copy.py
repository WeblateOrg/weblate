# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import shutil
from typing import TYPE_CHECKING, cast

from django.core.exceptions import PermissionDenied, ValidationError
from django.forms import model_to_dict
from django.utils.text import slugify
from django.utils.translation import gettext

from weblate.addons.models import Addon
from weblate.machinery.base import MachineTranslationError
from weblate.trans.autotranslate import BatchAutoTranslate
from weblate.trans.defines import COMPONENT_NAME_LENGTH
from weblate.trans.inherited_settings import INHERITABLE_COMPONENT_FLAGS
from weblate.utils.change_origin import get_acting_user

if TYPE_CHECKING:
    from collections.abc import Collection

    from weblate.auth.models import User
    from weblate.trans.models import Component
    from weblate.vcs.git import GitRepository


BASE_INHERITED_COMPONENT_FIELDS = (
    "vcs",
    "vcs_params",
    "license",
    "agreement",
    "source_language",
    "report_source_bugs",
    "hide_glossary_matches",
    "allow_translation_propagation",
    "contribute_project_tm",
    "enable_suggestions",
    "suggestion_voting",
    "suggestion_autoaccept",
    "check_flags",
    "enforced_checks",
    "new_lang",
    "language_code_style",
    "file_format_params",
    "commit_message",
    "add_message",
    "delete_message",
    "merge_message",
    "addon_message",
    "pull_message",
    "push_on_commit",
    "commit_pending_age",
    "edit_template",
    "manage_units",
    "variant_regex",
    "priority",
    "restricted",
    "key_filter",
    "secondary_language",
    *INHERITABLE_COMPONENT_FLAGS,
)


def get_inherited_component_fields(*extra_fields: str) -> tuple[str, ...]:
    """Return base inherited component fields extended by caller-specific fields."""
    return (*BASE_INHERITED_COMPONENT_FIELDS, *extra_fields)


def build_component_for_branch(
    source_component: Component,
    branch: str,
    *,
    name: str | None = None,
    slug: str | None = None,
) -> Component:
    """Build an unsaved component for another repository branch."""
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Component

    kwargs = model_to_dict(source_component, exclude=["id", "links"])
    kwargs["source_language"] = source_component.source_language
    kwargs["project"] = source_component.project
    kwargs["category"] = source_component.category
    kwargs["branch"] = branch
    kwargs["name"] = (
        name or f"{source_component.name} ({branch})"[:COMPONENT_NAME_LENGTH]
    )
    kwargs["slug"] = slug or slugify(
        f"{source_component.slug}-{branch.replace('/', '-')}"
    )[:COMPONENT_NAME_LENGTH].strip("-")
    return Component(**kwargs)


def should_copy_component_field(field: str, explicit_fields: Collection[str]) -> bool:
    """Return whether a component field should be copied from another component."""
    return not (
        field in INHERITABLE_COMPONENT_FLAGS
        and field.removeprefix("inherit_") in explicit_fields
    )


def copy_component_addons(
    component: Component,
    source_component: Component,
    *,
    same_project_only: bool,
    acting_user: User | None,
) -> None:
    """Copy compatible component-scoped add-ons from the source component."""
    if same_project_only and component.project_id != source_component.project_id:
        return

    addons = Addon.objects.filter(component=source_component, repo_scope=False)
    for addon in addons:
        if component.addon_set.filter(name=addon.name).exists():
            continue
        if not addon.addon.can_install(component=component):
            continue
        try:
            addon.addon.create(
                component=component,
                configuration=addon.configuration,
                acting_user=acting_user,
            )
        except ValidationError as error:
            component.log_warning("could not copy addon %s: %s", addon.name, error)


def replace_component_checkout(
    component: Component, source_component: Component
) -> bool:
    """Replace the destination checkout with a copy of the source checkout."""
    with source_component.repository.lock.read():
        if not os.path.isdir(source_component.full_path):
            return False

        if os.path.realpath(component.full_path) == os.path.realpath(
            source_component.full_path
        ):
            raise ValidationError(
                gettext("The source and destination checkouts must be different.")
            )

        # The source Git metadata can contain remote credentials and hooks. A
        # local copy must keep its own initialized repository instead.
        source_metadata_dir = source_component.repository.metadata_dir_name
        ignored_metadata_dirs = (
            set() if source_metadata_dir is None else {source_metadata_dir.casefold()}
        )
        ignored_metadata_dirs.add(".git")

        def ignore_vcs_metadata(_directory: str, names: list[str]) -> set[str]:
            return {name for name in names if name.casefold() in ignored_metadata_dirs}

        with component.repository.lock:
            os.makedirs(component.full_path, exist_ok=True)
            for entry in os.listdir(component.full_path):
                if entry == ".git":
                    continue
                target_name = os.path.join(component.full_path, entry)
                if os.path.isdir(target_name) and not os.path.islink(target_name):
                    shutil.rmtree(target_name)
                else:
                    os.unlink(target_name)
            shutil.copytree(
                source_component.full_path,
                component.full_path,
                dirs_exist_ok=True,
                ignore=ignore_vcs_metadata,
                symlinks=True,
            )

    return True


def normalize_local_copy_branch(component: Component) -> None:
    """Ensure copied local repositories use the component branch."""
    if not component.is_repo_local:
        return

    repository = cast("GitRepository", component.repository)

    with repository.lock:
        if repository.has_branch(component.branch):
            repository.execute(["checkout", component.branch], remote_op="none")
        else:
            repository.execute(["checkout", "-B", component.branch], remote_op="none")
        repository.branch = component.branch
        repository.clean_revision_cache()


def auto_translate_component_copy(
    component: Component, source_component: Component
) -> None:
    """Overlay current source translations on the copied checkout."""
    auto = BatchAutoTranslate(
        component,
        user=component.get_update_user(None),
        q="",
        mode="translate",
        component_wide=True,
        allow_non_shared_tm_source_components=True,
        enforce_permissions=False,
    )
    try:
        auto.perform(
            auto_source="others",
            source_component_ids=[source_component.pk],
            engines=[],
            threshold=0,
        )
    except PermissionDenied as error:
        component.log_warning(
            "automatic translation skipped: %s", error, dependencies=(source_component,)
        )

    if auto.busy:
        raise MachineTranslationError(auto.failure_message)

    for warning in auto.get_warnings():
        component.log_warning(
            "%s",
            warning,
            sensitive=True,
            public_message="Automatic translation reported a warning.",
            dependencies=(source_component,),
        )


def seed_component_from_source(
    component: Component,
    source_component: Component,
    *,
    skip_push: bool,
) -> bool:
    """Seed a newly created component from another component."""
    component.log_info("copying repository checkout")
    if skip_push:
        component.log_debug("skipping push for repository copy seed")

    if not replace_component_checkout(component, source_component):
        return False
    normalize_local_copy_branch(component)

    component.create_translations(force=True)
    auto_translate_component_copy(component, source_component)
    component.run_batched_checks()
    return True


def clone_component_addons(component: Component, source_component: Component) -> None:
    """Clone component-scoped add-ons from the source component."""
    copy_component_addons(
        component,
        source_component,
        same_project_only=True,
        acting_user=get_acting_user(),
    )
