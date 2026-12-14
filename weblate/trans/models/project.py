# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import time
from collections import UserDict
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast, overload

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, models, router, transaction
from django.db.models import Exists, F, Q, QuerySet, Value
from django.db.models.functions import Replace, Upper
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy

from weblate.auth.utils import validate_team_assignable_user
from weblate.checks.flags import Flags
from weblate.formats.models import FILE_FORMATS
from weblate.lang.models import Language
from weblate.memory.tasks import import_memory
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.base import AlertSeverity
from weblate.trans.defines import PROJECT_NAME_LENGTH
from weblate.trans.fields import RegexField
from weblate.trans.inherited_settings import (
    HUGE_INHERITABLE_SETTINGS,
    INHERITABLE_COMPONENT_SETTINGS,
    LANGUAGE_CODE_STYLE_CHOICES,
    NEW_LANG_CHOICES,
    InheritableLanguageSetting,
    InheritableListSetting,
    InheritableStringSetting,
    get_disabled_component_new_language_filter,
    get_inherit_field_name,
    should_disable_inheritance,
)
from weblate.trans.mixins import (
    CacheKeyMixin,
    LockMixin,
    PathMixin,
)
from weblate.trans.models.audit import log_setting_changes, should_track_field
from weblate.trans.validators import validate_check_flags, validate_enforced_checks
from weblate.utils.change_origin import (
    acting_user_context,
    capture_change_origin,
    get_acting_user,
)
from weblate.utils.files import remove_tree
from weblate.utils.licenses import get_license_choices
from weblate.utils.lock import LockScope, WeblateLock
from weblate.utils.render import (
    validate_render_addon,
    validate_render_commit,
    validate_render_component,
)
from weblate.utils.site import get_site_url
from weblate.utils.stats import ProjectLanguage, ProjectStats
from weblate.utils.validators import (
    WeblateURLValidator,
    validate_language_aliases,
    validate_project_name,
    validate_project_web,
    validate_slug,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, MutableMapping
    from uuid import UUID

    from ahocorasick_rs import AhoCorasick
    from django.db.models.base import Deferred

    from weblate.auth.models import AuthenticatedHttpRequest, Group, User
    from weblate.billing.models import Billing
    from weblate.machinery.types import SettingsDict
    from weblate.trans.models import Category
    from weblate.trans.models.alert import AlertQuerySet
    from weblate.trans.models.component import Component, ComponentQuerySet
    from weblate.trans.models.label import Label
    from weblate.utils.stats import GhostProjectLanguageStats
    from weblate.workspaces.models import Workspace


# Project-wide batched checks serialize across all propagating components and can
# legitimately wait behind another component finalization run for longer than
# the component-local lock timeout.
PROJECT_CHECKS_LOCK_TIMEOUT = 30


class CommitPolicyChoices(models.IntegerChoices):
    ALL = 0, gettext_lazy("Commit all translations regardless of quality")
    WITHOUT_NEEDS_EDITING = (
        20,
        gettext_lazy("Skip translations marked as needing editing"),
    )
    APPROVED_ONLY = 30, gettext_lazy("Only include approved translations")


class ProjectLanguageFactory(UserDict):
    def __init__(self, project: Project) -> None:
        super().__init__()
        self._project = project

    def __getitem__(self, key: Language) -> ProjectLanguage:
        try:
            return super().__getitem__(key.id)
        except KeyError:
            self[key.id] = result = ProjectLanguage(self._project, key)
            return result

    def preload(self) -> list[ProjectLanguage]:
        return [self[language] for language in self._project.languages]

    def preload_workflow_settings(
        self,
        instances: Iterable[ProjectLanguage | GhostProjectLanguageStats] | None = None,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.workflow import WorkflowSetting

        instances = self.preload() if instances is None else list(instances)
        for instance in instances:
            self.data[instance.language.id] = instance

        pending = {instance.language.id: instance for instance in instances}

        source_languages = set()
        for setting in (
            WorkflowSetting.objects.filter(
                Q(project=self._project)
                | Q(
                    project=None,
                    language__in=[instance.language for instance in instances],
                ),
            )
            .select_related("source_language")
            .order_by(F("project").desc(nulls_last=True))
        ):
            if setting.project_id and setting.source_language_id:
                source_languages.add(setting.source_language_id)
            if setting.language_id not in pending:
                continue
            pending[setting.language_id].__dict__["workflow_settings"] = setting
            del pending[setting.language_id]

        self._project.cache_translation_parent_language_ids(source_languages)

        # Indicate that there is no setting
        for instance in pending.values():
            instance.__dict__["workflow_settings"] = None

    def ensure_workflow_settings(
        self, instances: Iterable[ProjectLanguage | GhostProjectLanguageStats]
    ) -> None:
        """Load workflows that have not been resolved for these instances."""
        pending = [
            instance
            for instance in instances
            if "workflow_settings" not in instance.__dict__
        ]
        if pending:
            self.preload_workflow_settings(pending)


class ProjectQuerySet(QuerySet["Project", "Project"]):
    def order(self) -> Self:
        return self.order_by("name")

    def publicly_shared(self) -> Self:
        """Return projects whose sharing pages are publicly accessible."""
        return self.filter(
            Q(
                access_control__in=(
                    Project.ACCESS_PUBLIC,
                    Project.ACCESS_PROTECTED,
                )
            )
            | Q(public_sharing=True)
        )

    def only(self, *fields: str) -> Self:
        only_fields = set(fields)
        # These are used in Project.__init__
        only_fields.update(
            ("access_control", "translation_review", "source_review", "workspace")
        )
        return super().only(*only_fields)

    def search(self, query: str) -> Self:
        return self.filter(Q(name__icontains=query) | Q(slug__icontains=query))

    def defer_huge(self) -> Self:
        return self.defer(
            "instructions",
            "language_aliases",
            *HUGE_INHERITABLE_SETTINGS,
        )

    def prefetch_languages(self) -> Self:
        # Bitmap for languages
        language_map = set(
            self.values_list("id", "component__translation__language_id").union(
                self.values_list("id", "shared_components__translation__language_id")
            )
        )
        # All used languages
        languages = Language.objects.filter(
            id__in={
                language_id
                for _, language_id in language_map
                if language_id is not None
            }
        ).order()

        # Prefetch languages attribute
        for project in self:
            project.languages = [
                language
                for language in languages
                if (project.id, language.id) in language_map
            ]

        return self


def prefetch_project_flags(
    projects: Iterable[Project], user: User | None = None
) -> Iterable[Project]:
    id_lookup = {project.id: project for project in projects}
    if id_lookup:
        queryset = Project.objects.filter(id__in=id_lookup)
        # Fallback value for locking and alerts
        for project in projects:
            project.__dict__["locked"] = False
            project.__dict__["has_alerts"] = False
        # Indicate only diagnostics visible to the viewer, before aggregation.
        from weblate.trans.models.alert import Alert  # ruff: ignore[import-outside-top-level]

        alerts = Alert.objects.filter(
            dismissed_at__isnull=True, severity__gte=AlertSeverity.ERROR
        )
        if user is not None:
            alerts = alerts.filter_visible_conflicts(user)
            for project in projects:
                project.__dict__["visible_has_alerts"] = False
        for project_id in (
            queryset.filter(component__alert__in=alerts)
            .values_list("id", flat=True)
            .distinct()
        ):
            id_lookup[project_id].__dict__["has_alerts"] = True
            if user is not None:
                id_lookup[project_id].__dict__["visible_has_alerts"] = True
        # Indicate projects where all components are locked. Projects without
        # components are not locked.
        for project_id in (
            queryset.filter(component__isnull=False)
            .exclude(component__locked=False)
            .values_list("id", flat=True)
            .distinct()
        ):
            id_lookup[project_id].__dict__["locked"] = True

    # Prefetch source language ids
    key_lookup = {project.source_language_cache_key: project for project in projects}
    for item, value in cache.get_many(key_lookup.keys()).items():
        key_lookup[item].__dict__["source_language_ids"] = value
    return projects


class Project(models.Model, PathMixin, CacheKeyMixin, LockMixin):
    AUDIT_SETTINGS: ClassVar[tuple[str, ...]] = (
        "public_sharing",
        "enforced_2fa",
        "translation_review",
        "source_review",
        "commit_policy",
        "enable_hooks",
        "branch_discovery_component",
        "branch_discovery_exclude",
        "use_shared_tm",
        "contribute_shared_tm",
        "use_workspace_tm",
        "contribute_workspace_tm",
        "check_flags",
        "enforced_checks",
        "inherit_enforced_checks",
    )

    ACCESS_PUBLIC = 0
    ACCESS_PROTECTED = 1
    ACCESS_PRIVATE = 100
    ACCESS_CUSTOM = 200

    ACCESS_CHOICES = (
        (ACCESS_PUBLIC, gettext_lazy("Public")),
        (ACCESS_PROTECTED, gettext_lazy("Protected")),
        (ACCESS_PRIVATE, gettext_lazy("Private")),
        (ACCESS_CUSTOM, gettext_lazy("Custom")),
    )

    name = models.CharField(
        verbose_name=gettext_lazy("Project name"),
        max_length=PROJECT_NAME_LENGTH,
        unique=True,
        help_text=gettext_lazy("Display name"),
        validators=[validate_project_name],
    )
    slug = models.SlugField(
        verbose_name=gettext_lazy("URL slug"),
        unique=True,
        max_length=PROJECT_NAME_LENGTH,
        help_text=gettext_lazy("Name used in URLs and filenames."),
        validators=[validate_slug],
    )
    web = models.URLField(
        verbose_name=gettext_lazy("Project website"),
        blank=not settings.WEBSITE_REQUIRED,
        help_text=gettext_lazy("Main website of translated project."),
        validators=[WeblateURLValidator()],
    )
    instructions = models.TextField(
        verbose_name=gettext_lazy("Translation instructions"),
        blank=True,
        help_text=gettext_lazy("You can use Markdown and mention users by @username."),
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        verbose_name=gettext_lazy("Workspace"),
        on_delete=models.PROTECT,
        related_name="projects",
        null=True,
        blank=True,
        help_text=gettext_lazy(
            "Workspace this project belongs to. Standalone projects do not need one."
        ),
    )

    use_shared_tm = models.BooleanField(
        verbose_name=gettext_lazy("Use shared translation memory"),
        default=settings.DEFAULT_SHARED_TM,
        help_text=gettext_lazy(
            "Uses the pool of shared translations between projects."
        ),
    )
    contribute_shared_tm = models.BooleanField(
        verbose_name=gettext_lazy("Contribute to shared translation memory"),
        default=settings.DEFAULT_SHARED_TM,
        help_text=gettext_lazy(
            "Publishes source strings, translations, and project and component "
            "origin to the global shared translation memory. Project access "
            "control does not restrict this shared data."
        ),
    )
    use_workspace_tm = models.BooleanField(
        verbose_name=gettext_lazy("Use workspace translation memory"),
        default=settings.DEFAULT_WORKSPACE_TM,
        help_text=gettext_lazy(
            "Uses the pool of shared translations between projects in the workspace."
        ),
    )
    contribute_workspace_tm = models.BooleanField(
        verbose_name=gettext_lazy("Contribute to workspace translation memory"),
        default=settings.DEFAULT_WORKSPACE_TM,
        help_text=gettext_lazy(
            "Contributes translations to the pool shared between projects in the workspace."
        ),
    )
    autoclean_tm = models.BooleanField(
        verbose_name=gettext_lazy("Autoclean translation memory"),
        default=settings.DEFAULT_AUTOCLEAN_TM,
        help_text=gettext_lazy(
            "Automatically removes outdated and obsolete entries from translation memory."
        ),
    )
    access_control = models.IntegerField(
        default=settings.DEFAULT_ACCESS_CONTROL,
        db_index=True,
        choices=ACCESS_CHOICES,
        verbose_name=gettext_lazy("Access control"),
        help_text=gettext_lazy(
            "How to restrict access to this project is detailed in the documentation."
        ),
    )
    public_sharing = models.BooleanField(
        verbose_name=gettext_lazy("Public sharing"),
        default=False,
        help_text=gettext_lazy(
            "Allows anonymous access to the engage pages and status widgets "
            "for Private and Custom projects. Public and Protected projects "
            "are always publicly shared regardless of this setting."
        ),
    )

    enforced_2fa = models.BooleanField(
        verbose_name=gettext_lazy("Enforced two-factor authentication"),
        default=False,
        help_text=gettext_lazy(
            "Requires contributors to have two-factor authentication configured before being able to contribute."
        ),
    )
    # This should match definition in WorkflowSetting
    translation_review = models.BooleanField(
        verbose_name=gettext_lazy("Enable reviews"),
        default=settings.DEFAULT_TRANSLATION_REVIEW,
        help_text=gettext_lazy("Requires dedicated reviewers to approve translations."),
    )
    source_review = models.BooleanField(
        verbose_name=gettext_lazy("Enable source reviews"),
        default=settings.DEFAULT_SOURCE_REVIEW,
        help_text=gettext_lazy(
            "Requires dedicated reviewers to approve source strings."
        ),
    )
    commit_policy = models.IntegerField(
        verbose_name=gettext_lazy("Translation quality filter"),
        default=CommitPolicyChoices.ALL,
        choices=CommitPolicyChoices,
        help_text=gettext_lazy(
            "Select which translations should be included when committing changes. "
            "More restrictive options will skip translations with potential quality issues."
        ),
    )
    enable_hooks = models.BooleanField(
        verbose_name=gettext_lazy("Enable hooks"),
        default=True,
        help_text=gettext_lazy(
            "Whether to allow updating this repository by remote hooks."
        ),
    )
    branch_discovery_component = models.ForeignKey(
        "Component",
        verbose_name=gettext_lazy("Branch discovery source"),
        help_text=gettext_lazy(
            "Component whose settings are copied when a GitHub branch is discovered. "
            "Leave empty to disable branch discovery."
        ),
        related_name="+",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    branch_discovery_exclude = RegexField(
        verbose_name=gettext_lazy("Excluded branches"),
        help_text=gettext_lazy(
            "Regular expression matching GitHub branches that should not be discovered."
        ),
        max_length=200,
        default="",
        blank=True,
    )
    language_aliases = models.TextField(
        verbose_name=gettext_lazy("Language aliases"),
        default="",
        blank=True,
        help_text=gettext_lazy(
            "Comma-separated list of language code mappings, "
            "for example: en_GB:en,en_US:en"
        ),
        validators=[validate_language_aliases],
    )
    secondary_language = models.ForeignKey(
        Language,
        verbose_name=gettext_lazy("Secondary language"),
        help_text=gettext_lazy(
            "Additional language to show together with the source language while translating."
        ),
        default=None,
        blank=True,
        null=True,
        related_name="project_secondary_languages",
        on_delete=models.deletion.CASCADE,
    )
    check_flags = models.TextField(
        verbose_name=gettext_lazy("Translation flags"),
        default="",
        help_text=gettext_lazy(
            "Additional comma-separated flags to influence Weblate behavior."
        ),
        validators=[validate_check_flags],
        blank=True,
    )
    enforced_checks = models.JSONField(
        verbose_name=gettext_lazy("Enforced checks"),
        help_text=gettext_lazy("List of checks which can not be dismissed."),
        default=list,
        blank=True,
    )
    inherit_enforced_checks = models.BooleanField(
        default=True,
        verbose_name=gettext_lazy("Inherit enforced checks"),
        help_text=gettext_lazy("Use enforced checks from the workspace."),
    )
    license = models.CharField(
        verbose_name=gettext_lazy("Translation license"),
        max_length=150,
        blank=not settings.LICENSE_REQUIRED,
        default="",
        choices=get_license_choices(),
    )
    inherit_license = models.BooleanField(
        verbose_name=gettext_lazy("Inherit translation license"),
        default=True,
        help_text=gettext_lazy(
            "Use the translation license configured in the workspace."
        ),
    )
    agreement = models.TextField(
        verbose_name=gettext_lazy("Contributor license agreement"),
        blank=True,
        default="",
        help_text=gettext_lazy(
            "Contributor license agreement which needs to be approved before a user can "
            "translate components in this project."
        ),
    )
    inherit_agreement = models.BooleanField(
        verbose_name=gettext_lazy("Inherit contributor license agreement"),
        default=True,
        help_text=gettext_lazy(
            "Use the contributor license agreement configured in the workspace."
        ),
    )
    new_lang = models.CharField(
        verbose_name=gettext_lazy("Adding new translation"),
        max_length=10,
        choices=NEW_LANG_CHOICES,
        default="add",
        help_text=gettext_lazy("How to handle requests for creating new translations."),
    )
    inherit_new_lang = models.BooleanField(
        verbose_name=gettext_lazy("Inherit adding new translations"),
        default=True,
        help_text=gettext_lazy(
            "Use the adding new translations setting configured in the workspace."
        ),
    )
    language_code_style = models.CharField(
        verbose_name=gettext_lazy("Language code style"),
        max_length=20,
        choices=LANGUAGE_CODE_STYLE_CHOICES,
        default="",
        blank=True,
        help_text=gettext_lazy(
            "Customize language code used to generate the filename for "
            "translations created by Weblate."
        ),
    )
    inherit_language_code_style = models.BooleanField(
        verbose_name=gettext_lazy("Inherit language code style"),
        default=True,
        help_text=gettext_lazy(
            "Use the language code style configured in the workspace."
        ),
    )
    inherit_secondary_language = models.BooleanField(
        verbose_name=gettext_lazy("Inherit secondary language"),
        default=True,
        help_text=gettext_lazy(
            "Use the secondary language configured in the workspace."
        ),
    )
    commit_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when translating"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_commit],
        default=settings.DEFAULT_COMMIT_MESSAGE,
    )
    inherit_commit_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when translating"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when translating configured in the workspace."
        ),
    )
    add_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when adding translation"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_commit],
        default=settings.DEFAULT_ADD_MESSAGE,
    )
    inherit_add_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when adding translation"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when adding translation configured in the workspace."
        ),
    )
    delete_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when removing translation"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_commit],
        default=settings.DEFAULT_DELETE_MESSAGE,
    )
    inherit_delete_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when removing translation"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when removing translation configured in the workspace."
        ),
    )
    merge_message = models.TextField(
        # Translators: The commit message, for when merging the translation
        verbose_name=gettext_lazy("Commit message when merging translation"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_component],
        default=settings.DEFAULT_MERGE_MESSAGE,
    )
    inherit_merge_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when merging translation"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when merging translation configured in the workspace."
        ),
    )
    addon_message = models.TextField(
        verbose_name=gettext_lazy("Commit message when add-on makes a change"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_addon],
        default=settings.DEFAULT_ADDON_MESSAGE,
    )
    inherit_addon_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit commit message when add-on makes a change"),
        default=True,
        help_text=gettext_lazy(
            "Use the commit message when add-on makes a change configured in the workspace."
        ),
    )
    pull_message = models.TextField(
        verbose_name=gettext_lazy("Merge request message"),
        help_text=gettext_lazy(
            "You can use template language for various info, "
            "please consult the documentation for more details."
        ),
        validators=[validate_render_addon],
        default=settings.DEFAULT_PULL_MESSAGE,
    )
    inherit_pull_message = models.BooleanField(
        verbose_name=gettext_lazy("Inherit merge request message"),
        default=True,
        help_text=gettext_lazy(
            "Use the merge request message configured in the workspace."
        ),
    )

    is_lockable: ClassVar[bool] = True
    lockable_count: ClassVar[bool] = True
    remove_permission = "project.edit"
    settings_permission = "project.edit"

    objects = ProjectQuerySet.as_manager()

    # Used when updating for object removal
    billings_to_update: list[int]
    # Workspace loaded with this instance; used to detect workspace changes.
    billing_original_workspace_id: UUID | Deferred | None
    # Old workspace captured by pre_save for one post_save billing recalculation.
    billing_workspace_changed: bool
    billing_previous_workspace_id: UUID | None
    _all_glossaries_cache: tuple[int, list[Component]] | None = None
    _glossaries_cache: tuple[int, list[Component]] | None = None
    _glossary_automaton_cache: tuple[int, AhoCorasick] | None = None

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        verbose_name = "Project"
        verbose_name_plural = "Projects"
        constraints = [  # ruff: ignore[mutable-class-default]
            models.UniqueConstraint(Upper("slug"), name="project_slug_ci_unique"),
        ]

    def __str__(self) -> str:
        return self.name

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.renamed_teams: list[tuple[str, str]] = []
        self.old_access_control = self.__dict__.get("access_control", models.DEFERRED)
        self.old_translation_review = self.__dict__.get(
            "translation_review", models.DEFERRED
        )
        self.old_source_review = self.__dict__.get("source_review", models.DEFERRED)
        self.old_branch_discovery_component_id = self.__dict__.get(
            "branch_discovery_component_id", models.DEFERRED
        )
        self.stats = ProjectStats(self)
        self.project_languages = ProjectLanguageFactory(self)
        self.label_cleanups: set[int] = set()
        self.languages_cache: dict[str, Language] = {}
        self.billing_original_workspace_id = self.__dict__.get(
            "workspace_id", models.DEFERRED
        )

    def save(self, *args, **kwargs) -> None:
        self.renamed_teams.clear()
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        save_trackers = (
            self.old_access_control,
            self.old_translation_review,
            self.old_source_review,
            self.billing_original_workspace_id,
        )
        original_state = (self.pk, self._state.adding, self._state.db)
        moved_paths: list[tuple[str, str]] = []
        created_paths: list[str] = []
        committed = False

        def mark_committed() -> None:
            nonlocal committed
            committed = True

        workspace = (
            Q(workspace_id=self.workspace_id)
            if self.workspace_id is not None
            else Q(workspace__isnull=True)
        )
        if (
            self.pk
            and Project.objects.using(using)
            .filter(pk=self.pk)
            .exclude(workspace)
            .exists()
        ):
            self.validate_machinery_workspace_change()

        with ExitStack() as stack:
            try:
                with transaction.atomic(using=using):
                    # Register first so a later callback failure cannot undo
                    # a filesystem move after the database has committed.
                    transaction.on_commit(
                        capture_change_origin(mark_committed), using=using
                    )
                    old = (
                        Project.objects.using(using).get(pk=self.pk)
                        if self.pk
                        else None
                    )
                    self._save_project_with_checks(
                        old, stack, created_paths, moved_paths, *args, **kwargs
                    )
            except Exception:
                if committed:
                    raise
                try:
                    for path in created_paths:
                        remove_tree(path, ignore_errors=True)
                    for old_path, new_path in moved_paths:
                        if not os.path.lexists(old_path) and os.path.exists(new_path):
                            os.rename(new_path, old_path)
                finally:
                    # Database rollback does not restore attributes or paths.
                    (
                        self.old_access_control,
                        self.old_translation_review,
                        self.old_source_review,
                        self.billing_original_workspace_id,
                    ) = save_trackers
                    self.pk, self._state.adding, self._state.db = original_state
                    self.renamed_teams.clear()
                    self.invalidate_path_cache()
                raise

    def validate_machinery_workspace_change(self) -> None:
        """Validate suggestion installations for this project's proposed workspace."""
        from weblate.machinery.models import (  # ruff: ignore[import-outside-top-level]
            MachineryInstallation,
            validate_internal_installations_for_project,
        )

        if self.workspace_id:
            own = set(
                MachineryInstallation.objects.filter(project=self)
                .exclude(slug="")
                .values_list("slug", flat=True)
            )
            inherited = set(
                MachineryInstallation.objects.filter(workspace_id=self.workspace_id)
                .exclude(slug="")
                .values_list("slug", flat=True)
            )
            if own & inherited:
                raise ValidationError(
                    gettext(
                        "Translation service slugs conflict with the new workspace."
                    )
                )
        validate_internal_installations_for_project(self)

    def _save_project_with_checks(
        self,
        old: Project | None,
        stack: ExitStack,
        created_paths: list[str],
        moved_paths: list[tuple[str, str]],
        *args,
        **kwargs,
    ) -> None:
        update_fields = kwargs.get("update_fields")
        if (
            old is not None
            and old.slug != self.slug
            and should_track_field(self, "slug", update_fields)
        ):
            self.prepare_storage_move(
                old, stack, old.component_set.with_repo().order_by("pk")
            )
        boundary_changed = old is not None and any(
            (
                update_fields is None
                or field.removesuffix("_id") in update_fields
                or field in update_fields
            )
            and getattr(old, field) != getattr(self, field)
            for field in ("workspace_id", "access_control")
        )
        if not boundary_changed or old is None:
            self._save_project(old, created_paths, moved_paths, *args, **kwargs)
            return

        from weblate.checks.locks import lock_check_projects  # ruff: ignore[import-outside-top-level]
        from weblate.trans.propagation import refresh_propagation_checks  # ruff: ignore[import-outside-top-level]

        lock_check_projects(
            {self.pk},
            workspace_ids={
                workspace_id
                for workspace_id in (old.workspace_id, self.workspace_id)
                if workspace_id is not None
            },
            exclusive=True,
        )
        old = Project.objects.get(pk=self.pk)
        affected = {self.pk}
        affected.update(
            Project.objects.filter(
                workspace_id__in={
                    workspace_id
                    for workspace_id in (old.workspace_id, self.workspace_id)
                    if workspace_id is not None
                }
            ).values_list("pk", flat=True)
        )
        self._save_project(old, created_paths, moved_paths, *args, **kwargs)
        refresh_propagation_checks(affected)

    def _save_project(
        self,
        old: Project | None,
        created_paths: list[str],
        moved_paths: list[tuple[str, str]],
        *args,
        **kwargs,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import component_alerts

        # ruff: ignore[import-outside-top-level]
        from weblate.utils.tasks import update_workspace_stats

        update_tm = self.contribute_shared_tm or self.effective_contribute_workspace_tm

        # Renaming detection
        old_effective_contribute_workspace_tm = False
        old_workspace_id = None
        old_effective_check_flags = ""
        update_fields = kwargs.get("update_fields")
        if old is not None:
            old_effective_contribute_workspace_tm = (
                old.effective_contribute_workspace_tm
            )
            old_workspace_id = old.workspace_id
            old_effective_check_flags = old.effective_check_flags.format()
            update_fields_set = None if update_fields is None else set(update_fields)
            for field in INHERITABLE_COMPONENT_SETTINGS:
                if should_disable_inheritance(self, old, field):
                    inherit = get_inherit_field_name(field)
                    setattr(self, inherit, False)
                    if update_fields_set is not None:
                        update_fields_set.add(inherit)
            if update_fields_set is not None:
                kwargs["update_fields"] = update_fields_set
                update_fields = update_fields_set
            # Generate change entries for changes
            self.generate_changes(old, update_fields=update_fields)
            update_tm = (
                self.contribute_shared_tm and not old.contribute_shared_tm
            ) or (
                self.effective_contribute_workspace_tm
                and not old_effective_contribute_workspace_tm
            )

        slug_changed = (
            old is not None
            and should_track_field(self, "slug", update_fields)
            and old.slug != self.slug
        )
        if not slug_changed:
            self._create_path_for_save(created_paths)

        super().save(*args, **kwargs)

        if slug_changed:
            self.check_rename(old, moved_paths=moved_paths)
            self._update_component_repository_links()
            self._create_path_for_save(created_paths)

        if old is not None:
            if (
                should_track_field(self, "instructions", update_fields)
                and old.instructions != self.instructions
            ) or (
                should_track_field(self, "access_control", update_fields)
                and old.access_control != self.access_control
            ):
                self._clear_translation_instructions_guidance_alert()

            # Update alerts if needed
            if old.web != self.web:
                component_alerts.delay_on_commit(
                    list(self.component_set.values_list("id", flat=True))
                )

            # Update glossaries if needed
            if old.name != self.name:
                self.component_set.filter(
                    is_glossary=True, name__contains=old.name
                ).update(name=Replace("name", Value(old.name), Value(self.name)))
            if old_effective_check_flags != self.effective_check_flags.format():
                transaction.on_commit(
                    capture_change_origin(
                        lambda: self.schedule_component_check_updates(update_state=True)
                    )
                )
            if old.effective_enforced_checks != self.effective_enforced_checks:
                transaction.on_commit(
                    capture_change_origin(
                        self.schedule_component_enforced_checks_updates
                    )
                )
            update_tm = self.update_memory_scope_changes(
                old,
                old_effective_contribute_workspace_tm,
                old_workspace_id,
                update_tm,
            )
            if (
                should_track_field(self, "workspace", update_fields)
                and old_workspace_id != self.workspace_id
            ):
                update_workspace_stats.delay_on_commit(
                    [
                        str(workspace_id)
                        for workspace_id in (old_workspace_id, self.workspace_id)
                        if workspace_id is not None
                    ]
                )

        # Update translation memory on enabled sharing
        if update_tm:
            import_memory.delay_on_commit(self.id)
        self.billing_original_workspace_id = self.workspace_id

    def _create_path_for_save(self, created_paths: list[str]) -> None:
        # Record ownership only after directory creation succeeds, so rollback
        # leaves existing directories and concurrent creations untouched.
        if self.create_path():
            created_paths.append(self.full_path)

    def _update_component_repository_links(self) -> None:
        for component in self.component_set.iterator():
            component.linked_children.update(repo=component.get_repo_link_url())

    @property
    def effective_use_workspace_tm(self) -> bool:
        if not self.use_workspace_tm:
            return False
        workspace = self.workspace
        if workspace is None:
            return False
        return workspace.use_workspace_tm

    @property
    def effective_contribute_workspace_tm(self) -> bool:
        if not self.contribute_workspace_tm:
            return False
        workspace = self.workspace
        if workspace is None:
            return False
        return workspace.contribute_workspace_tm

    @property
    def effective_enforced_checks(self) -> list[str]:
        """Effective enforced checks for the project."""
        return cast("list[str]", self.get_effective_setting("enforced_checks"))

    def update_memory_scope_changes(
        self,
        old: Project,
        old_effective_contribute_workspace_tm: bool,
        old_workspace_id: UUID | None,
        update_tm: bool,
    ) -> bool:
        if old.contribute_shared_tm and not self.contribute_shared_tm:
            self.delete_shared_memory_scope()
        if old_effective_contribute_workspace_tm and (
            not self.effective_contribute_workspace_tm
            or old_workspace_id != self.workspace_id
        ):
            self.delete_workspace_memory_scope(old_workspace_id)
        return update_tm or (
            self.effective_contribute_workspace_tm
            and old_workspace_id != self.workspace_id
        )

    def delete_shared_memory_scope(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.memory.models import Memory, MemoryScope

        Memory.objects.delete_scope(
            Q(scope=MemoryScope.SCOPE_SHARED, source_project=self),
            delete_legacy=False,
        )

    def delete_workspace_memory_scope(self, workspace_id) -> None:
        if workspace_id is None:
            return
        # ruff: ignore[import-outside-top-level]
        from weblate.memory.models import Memory, MemoryScope

        Memory.objects.delete_scope(
            Q(
                scope=MemoryScope.SCOPE_WORKSPACE,
                workspace_id=workspace_id,
                source_project=self,
            ),
            delete_legacy=False,
        )

    def _clear_translation_instructions_guidance_alert(self) -> None:
        if (
            self.instructions
            or self.access_control not in {self.ACCESS_PUBLIC, self.ACCESS_PROTECTED}
            or settings.REQUIRE_LOGIN
        ):
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.models import Alert

            Alert.objects.filter(
                component__project=self, name="MissingTranslationInstructions"
            ).delete()

    def schedule_component_check_updates(self, *, update_state: bool = False) -> None:
        for component in self.component_set.iterator():
            component.schedule_update_checks(update_state=update_state)

    def schedule_component_enforced_checks_updates(self) -> None:
        """Trigger enforced checks updates on all components in this project."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.tasks import update_enforced_checks

        for component in self.component_set.iterator():
            update_enforced_checks.delay_on_commit(component.pk)

    def validate_slug_unique(self) -> None:
        if (
            self.slug
            and Project.objects.filter(slug__iexact=self.slug)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {"slug": self.unique_error_message(Project, ("slug",))}
            )

    def validate_unique(self, exclude: Collection[str] | None = None) -> None:
        excluded = set(exclude or ())
        errors: dict[str, list[ValidationError]] = {}
        try:
            super().validate_unique(exclude=excluded | {"slug"})
        except ValidationError as error:
            error.update_error_dict(errors)
        if "slug" not in excluded:
            try:
                self.validate_slug_unique()
            except ValidationError as error:
                error.update_error_dict(errors)
        if errors:
            raise ValidationError(errors)

    def clean_branch_discovery_component(self) -> None:
        # Only validate a changed source, so that a source which became
        # ineligible does not block saving unrelated settings
        if (
            self.branch_discovery_component_id is None
            or self.branch_discovery_component_id
            == self.old_branch_discovery_component_id
        ):
            return
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.branch_discovery import is_branch_discovery_source

        source = self.branch_discovery_component
        if source is None:
            return
        if source.project_id != self.pk:
            raise ValidationError(
                {
                    "branch_discovery_component": gettext(
                        "Branch discovery source must belong to this project."
                    )
                }
            )
        if not is_branch_discovery_source(source):
            raise ValidationError(
                {
                    "branch_discovery_component": gettext(
                        "Branch discovery source must use the GitHub App version "
                        "control system and its own repository."
                    )
                }
            )

    def clean(self) -> None:
        super().clean()
        self.clean_branch_discovery_component()
        if (
            settings.OFFER_HOSTING
            and self.use_shared_tm
            and self.pk
            and self.component_set.filter(restricted=True).exists()
        ):
            raise ValidationError(
                {
                    "use_shared_tm": gettext(
                        "Shared translation memory can not be enabled while the project has restricted components."
                    )
                }
            )
        validate_enforced_checks(self.enforced_checks)
        if self.web:
            try:
                validate_project_web(self.web, project_slug=self.slug or None)
            except ValidationError as error:
                raise ValidationError({"web": error.messages}) from error

    def uses_workspace_setting(self, field: str) -> bool:
        """Return whether a project setting is inherited from the workspace."""
        return (
            field in INHERITABLE_COMPONENT_SETTINGS
            and self.workspace_id is not None
            and getattr(self, get_inherit_field_name(field), False)
        )

    @overload
    def get_effective_setting(self, field: InheritableStringSetting) -> str: ...

    @overload
    def get_effective_setting(
        self, field: InheritableLanguageSetting
    ) -> Language | None: ...

    @overload
    def get_effective_setting(self, field: InheritableListSetting) -> list[str]: ...

    @overload
    def get_effective_setting(
        self, field: str
    ) -> str | Language | list[str] | None: ...

    def get_effective_setting(self, field: str) -> str | Language | list[str] | None:
        """Return setting value after applying workspace inheritance."""
        if self.uses_workspace_setting(field):
            return getattr(self.workspace, field)
        return getattr(self, field)

    def get_effective_setting_owner(self, field: str):
        """Return object owning the effective setting value."""
        if self.uses_workspace_setting(field):
            return self.workspace
        return self

    @cached_property
    def effective_check_flags(self) -> Flags:
        """Return parsed project flags including workspace defaults."""
        workspace = self.workspace
        if workspace is not None:
            return Flags(workspace.check_flags, self.check_flags)
        return Flags(self.check_flags)

    def propagation_checks_lock(self, component_name: str | None = None) -> WeblateLock:
        from weblate.trans.propagation import get_propagation_scope  # ruff: ignore[import-outside-top-level]

        scope = get_propagation_scope(self)
        if scope != "project":
            key = str(self.workspace_id)
            if scope == "component_name":
                if component_name is None:
                    msg = "Component name required for propagation check lock"
                    raise ValueError(msg)
                key = f"{key}:{component_name}"
            return WeblateLock(
                scope=LockScope.WORKSPACE_CHECKS,
                key=key,
                timeout=PROJECT_CHECKS_LOCK_TIMEOUT,
                origin=self.full_slug,
            )
        return self.checks_lock

    @cached_property
    def checks_lock(self):
        return WeblateLock(
            scope=LockScope.PROJECT_CHECKS,
            key=self.pk,
            timeout=PROJECT_CHECKS_LOCK_TIMEOUT,
            origin=self.full_slug,
        )

    def generate_changes(
        self, old: Project, update_fields: Collection[str] | None = None
    ) -> None:
        tracked = (("slug", ActionEvents.RENAME_PROJECT),)
        for attribute, action in tracked:
            if not should_track_field(self, attribute, update_fields):
                continue
            old_value = getattr(old, attribute)
            current_value = getattr(self, attribute)
            if old_value != current_value:
                self.change_set.create(
                    action=action,
                    old=old_value,
                    target=current_value,
                    user=get_acting_user(),
                )
        if (
            should_track_field(self, "access_control", update_fields)
            and old.access_control != self.access_control
        ):
            self.change_set.create(
                action=ActionEvents.ACCESS_EDIT,
                user=get_acting_user(),
                details={
                    "access_control": self.access_control,
                    "old_access_control": old.access_control,
                },
            )
        if (
            should_track_field(self, "workspace", update_fields)
            and old.workspace_id != self.workspace_id
        ):
            self.change_set.create(
                action=ActionEvents.MOVE_PROJECT,
                old=str(old.workspace_id or ""),
                target=str(self.workspace_id or ""),
                workspace=self.workspace,
                user=get_acting_user(),
                details={
                    "old_workspace": (
                        str(old.workspace_id) if old.workspace_id else None
                    ),
                    "old_workspace_name": str(old.workspace_id or ""),
                    "workspace": str(self.workspace_id) if self.workspace_id else None,
                    "workspace_name": str(self.workspace_id or ""),
                },
            )
        log_setting_changes(
            self,
            old,
            self.AUDIT_SETTINGS,
            ActionEvents.PROJECT_SETTING_CHANGE,
            get_acting_user(),
            update_fields,
        )

    @cached_property
    def language_aliases_dict(self) -> dict[str, str]:
        if not self.language_aliases:
            return {}
        return dict(part.split(":") for part in self.language_aliases.split(","))

    def add_user(
        self, user: User, group: str | None = None, *, allow_bot: bool = False
    ) -> None:
        """Add user based on username or email address."""
        validate_team_assignable_user(user, allow_bot=allow_bot)
        implicit_group = False
        if group is None:
            implicit_group = True
            if self.access_control != self.ACCESS_PUBLIC:
                group = "Translate"
            elif self.source_review or self.translation_review:
                group = "Review"
            else:
                group = "Administration"
        group_objs: Iterable[Group]
        try:
            group_objs = [self.defined_groups.get(name=group)]
        except ObjectDoesNotExist:
            if group == "Administration" or implicit_group:
                group_objs = self.defined_groups.all()
            else:
                raise
        for team in group_objs:
            user.add_team(None, team)
        user.profile.watched.add(self)

    def remove_user(self, user: User) -> None:
        """Add user based on username or email address."""
        for group in self.defined_groups.iterator():
            user.remove_team(None, group)

    def get_url_path(self) -> tuple[str, ...]:
        return (self.slug,)

    def get_widgets_url(self) -> str:
        """Return absolute URL for widgets."""
        return get_site_url(reverse("widgets", kwargs={"path": self.get_url_path()}))

    def get_share_url(self) -> str:
        """Return absolute URL usable for sharing."""
        return get_site_url(reverse("engage", kwargs={"path": self.get_url_path()}))

    @property
    def is_publicly_shared(self) -> bool:
        """Whether engage pages and widgets are publicly accessible."""
        return (
            self.access_control
            in {
                self.ACCESS_PUBLIC,
                self.ACCESS_PROTECTED,
            }
            or self.public_sharing
        )

    @cached_property
    def locked(self) -> bool:
        return self.unlocked_components == 0 and self.locked_components > 0

    def can_unlock(self) -> bool:
        return self.locked_components > 0

    def can_lock(self) -> bool:
        return self.unlocked_components > 0

    @cached_property
    def unlocked_components(self) -> int:
        return self.component_set.filter(locked=False).count()

    @cached_property
    def locked_components(self) -> int:
        return self.component_set.filter(locked=True).count()

    @cached_property
    def languages(self) -> Iterable[Language]:
        """Return list of all languages used in project."""
        return Language.objects.filter(pk__in=self._get_language_ids_queryset()).order()

    def has_language(self, language: Language) -> bool:
        """Return whether project has a translation in given language."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Translation

        if Translation.objects.filter(
            component__project=self, language_id=language.pk
        ).exists():
            return True
        return Translation.objects.filter(
            component__links=self, language_id=language.pk
        ).exists()

    def _get_language_ids_queryset(self) -> QuerySet:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Translation

        own = Translation.objects.filter(component__project=self).values_list(
            "language_id", flat=True
        )
        shared = Translation.objects.filter(component__links=self).values_list(
            "language_id", flat=True
        )
        # Keep the own/shared branches separate. PostgreSQL can plan this much
        # better than the equivalent LEFT JOIN + OR predicate used by the
        # language listing on large projects with shared components.
        return own.union(shared)

    def get_languages_count(self) -> int:
        """Return count of all languages used in project."""
        return self._get_language_ids_queryset().count()

    @property
    def count_pending_units(self) -> int:
        """Check whether there are any uncommitted changes."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        return Unit.objects.filter(
            translation__component__project=self, pending_changes__isnull=False
        ).count()

    def needs_commit(self) -> bool:
        """Check whether there are some not committed changes."""
        return self.count_pending_units > 0

    def on_repo_components(
        self,
        use_all: bool,
        func: str,
        *args,
        repo_components: Iterable[Component] | None = None,
        **kwargs,
    ) -> bool:
        """Perform operation on all repository components."""
        if repo_components is None:
            repo_components = self.all_repo_components
        generator = (
            getattr(component, func)(*args, **kwargs) for component in repo_components
        )
        if use_all:
            # Call methods on all components as this performs an operation
            return all(list(generator))
        # This is status checking, call only needed methods
        return any(generator)

    def commit_pending(
        self,
        reason: str,
        user: User,
        *,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Commit any pending changes."""
        return self.on_repo_components(
            True,
            "commit_pending",
            reason,
            user,
            repo_components=repo_components,
        )

    def repo_needs_merge(
        self, *, repo_components: Iterable[Component] | None = None
    ) -> bool:
        return self.on_repo_components(
            False, "repo_needs_merge", repo_components=repo_components
        )

    def repo_needs_push(
        self, *, repo_components: Iterable[Component] | None = None
    ) -> bool:
        return self.on_repo_components(
            False, "repo_needs_push", repo_components=repo_components
        )

    def do_update(
        self,
        request: AuthenticatedHttpRequest | None = None,
        method: str | None = None,
        *,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Update all Git repos."""
        return self.on_repo_components(
            True,
            "do_update",
            request,
            method=method,
            repo_components=repo_components,
        )

    def do_push(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Push all Git repos."""
        return self.on_repo_components(
            True, "do_push", request, repo_components=repo_components
        )

    def do_reset(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        keep_changes: bool = False,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Push all Git repos."""
        return self.on_repo_components(
            True,
            "do_reset",
            request,
            keep_changes=keep_changes,
            repo_components=repo_components,
        )

    def do_cleanup(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Push all Git repos."""
        return self.on_repo_components(
            True, "do_cleanup", request, repo_components=repo_components
        )

    def do_file_sync(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Force updating of all files."""
        return self.on_repo_components(
            True, "do_file_sync", request, repo_components=repo_components
        )

    def do_file_scan(
        self,
        request: AuthenticatedHttpRequest | None = None,
        *,
        repo_components: Iterable[Component] | None = None,
    ) -> bool:
        """Rescanls all VCS repos."""
        return self.on_repo_components(
            True, "do_file_scan", request, repo_components=repo_components
        )

    def has_push_configuration(
        self, *, repo_components: Iterable[Component] | None = None
    ) -> bool:
        """Check whether any suprojects can push."""
        return self.on_repo_components(
            False, "has_push_configuration", repo_components=repo_components
        )

    def can_push(self, *, repo_components: Iterable[Component] | None = None) -> bool:
        """Check whether any suprojects can push."""
        return self.on_repo_components(
            False, "can_push", repo_components=repo_components
        )

    @cached_property
    def all_repo_components(self) -> list[Component]:
        """Return list of all unique VCS components."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Alert

        alert_prefetch = models.Prefetch(
            "alert_set", queryset=Alert.objects.order_component()
        )
        result = list(self.component_set.with_repo().prefetch_related(alert_prefetch))
        included = {component.id for component in result}

        linked = self.component_set.filter(
            repo__startswith="weblate:"
        ).prefetch_related(alert_prefetch)
        for other in linked:
            if other.linked_component_id in included:
                continue
            included.add(other.linked_component_id)
            result.append(other)

        return result

    @cached_property
    def billings(self) -> list[Billing]:
        if "weblate.billing" not in settings.INSTALLED_APPS or not self.workspace_id:
            return []
        # ruff: ignore[import-outside-top-level]
        from weblate.billing.models import Billing

        objects = Billing.objects
        if self._state.db is not None:
            objects = objects.db_manager(self._state.db)
        return list(
            objects.filter(workspace_id=self.workspace_id).select_related("plan")
        )

    @property
    def libre_cleanup_alerts(self) -> tuple[str, ...]:
        if settings.OFFER_HOSTING and self.billings:
            return self.billing.libre_cleanup_alerts
        return ()

    @property
    def billing(self) -> Billing:
        return self.billings[0]

    @cached_property
    def paid(self) -> bool:
        return not self.billings or any(billing.paid for billing in self.billings)

    @cached_property
    def is_trial(self) -> bool:
        return any(billing.is_trial for billing in self.billings)

    @cached_property
    def is_libre_trial(self) -> bool:
        return any(billing.is_libre_trial for billing in self.billings)

    def post_create(self, user: User, billing: Billing | None = None) -> None:
        with acting_user_context(user):
            if billing:
                billing.add_project(self)
                if billing.plan.change_access_control:
                    self.access_control = Project.ACCESS_PRIVATE
                else:
                    self.access_control = Project.ACCESS_PUBLIC
                self.save()
            if not user.is_superuser:
                self.add_user(user, "Administration")
            self.change_set.create(
                action=ActionEvents.CREATE_PROJECT, user=user, author=user
            )

    @cached_property
    def all_active_alerts(self) -> AlertQuerySet:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Alert

        result = Alert.objects.filter(
            component__project=self, dismissed_at__isnull=True
        ).order()
        list(result)
        return result

    @cached_property
    def all_problem_alerts(self) -> AlertQuerySet:
        return self.all_active_alerts.filter(severity__gte=AlertSeverity.ERROR)

    @cached_property
    def has_alerts(self) -> bool:
        return self.all_problem_alerts.exists()

    @cached_property
    def all_admins(self) -> QuerySet[User]:
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import User

        return (
            User.objects.all_admins(self).exclude(is_bot=True).select_related("profile")
        )

    @cached_property
    def all_reviewers(self) -> QuerySet[User]:
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import User

        if not self.enable_review:
            return User.objects.none()
        return (
            User.objects.all_reviewers(self)
            .exclude(is_bot=True)
            .select_related("profile")
        )

    def get_child_components_access(
        self,
        user: User,
        filter_callback: Callable[[ComponentQuerySet], ComponentQuerySet] | None = None,
    ) -> ComponentQuerySet:
        """
        List child components.

        This is slower than child_components, but allows additional
        filtering on the result.
        """

        def filter_access(qs: ComponentQuerySet) -> ComponentQuerySet:
            if filter_callback:
                qs = filter_callback(qs)
            return qs.filter_access(user).prefetch()

        return self.get_child_components_filter(filter_access).order()

    @cached_property
    def has_shared_components(self) -> bool:
        return self.shared_components.exists()

    def get_child_components_filter(
        self, filter_callback: Callable[[ComponentQuerySet], ComponentQuerySet]
    ) -> ComponentQuerySet:
        own = filter_callback(self.component_set.defer_huge())
        if self.has_shared_components:
            shared = filter_callback(self.shared_components.defer_huge())
            return (own | shared).distinct()
        return own

    @cached_property
    def child_components(self) -> ComponentQuerySet:
        return self.get_child_components_filter(lambda qs: qs)

    @property
    def source_language_cache_key(self) -> str:
        return f"project-source-language-ids-{self.pk}"

    _translation_parent_cache_generation: ClassVar[int] = 0

    @classmethod
    def invalidate_translation_parent_cache(cls) -> None:
        """Invalidate live project instances after a local workflow change."""
        cls._translation_parent_cache_generation += 1

    def cache_translation_parent_language_ids(self, language_ids: set[int]) -> None:
        self.__dict__["_translation_parent_language_ids"] = (
            self._translation_parent_cache_generation,
            language_ids,
        )

    @property
    def translation_parent_language_ids(self) -> set[int]:
        """Languages whose edits can affect custom translation dependencies."""
        from weblate.trans.models.source import current_source_workflows  # ruff: ignore[import-outside-top-level]

        workflows = current_source_workflows(self.pk, using=self._state.db or "default")
        if workflows is not None:
            return set(workflows.values())
        cached = self.__dict__.get("_translation_parent_language_ids")
        if cached is None or cached[0] != self._translation_parent_cache_generation:
            language_ids = set(
                self.workflowsetting_set.exclude(source_language=None).values_list(
                    "source_language_id", flat=True
                )
            )
            self.cache_translation_parent_language_ids(language_ids)
            return language_ids
        return cached[1]

    def get_glossary_tsv_cache_key(
        self,
        source_language: Language,
        language: Language,
        *,
        version: int | None = None,
    ) -> str:
        if version is None:
            version = self.glossary_automaton_cache_version
        return (
            f"project-glossary-tsv-v2-{self.pk}-{version}-"
            f"{source_language.code}-{language.code}"
        )

    def invalidate_source_language_cache(self) -> None:
        cache.delete(self.source_language_cache_key)

    @cached_property
    def source_language_ids(self) -> set[int]:
        cached = cache.get(self.source_language_cache_key)
        if cached is not None:
            return cached
        result = set(
            self.child_components.values_list("source_language_id", flat=True)
            .distinct()
            .iterator()
        )
        cache.set(self.source_language_cache_key, result, 7 * 24 * 3600)
        return result

    def scratch_create_component(
        self,
        name: str,
        slug: str,
        source_language: Language,
        file_format: str,
        has_template: bool | None = None,
        is_glossary: bool = False,
        acting_user: User | None = None,
        **kwargs,
    ) -> Component:
        with acting_user_context(
            acting_user if acting_user is not None else get_acting_user()
        ):
            format_cls = FILE_FORMATS[file_format]
            if has_template is None:
                has_template = format_cls.monolingual is None or format_cls.monolingual
            if has_template:
                template = f"{source_language.code}.{format_cls.extension()}"
            else:
                template = ""
            kwargs.setdefault("restricted", settings.DEFAULT_RESTRICTED_COMPONENT)
            kwargs.update(
                {
                    "project": self,
                    "file_format": file_format,
                    "filemask": f"*.{format_cls.extension()}",
                    "template": template,
                    "vcs": "local",
                    "repo": "local:",
                    "source_language": source_language,
                    "manage_units": True,
                    "is_glossary": is_glossary,
                }
            )
            for field in INHERITABLE_COMPONENT_SETTINGS:
                inherit = get_inherit_field_name(field)
                kwargs.setdefault(inherit, field not in kwargs)
            # Create component
            if is_glossary:
                try:
                    return self.component_set.get(name=name, slug=slug)
                except self.component_set.model.DoesNotExist:
                    pass
            component = self.component_set.model(name=name, slug=slug, **kwargs)
            try:
                with transaction.atomic():
                    component.save(force_insert=True)
            except IntegrityError:
                if is_glossary:
                    try:
                        return self.component_set.get(name=name, slug=slug)
                    except self.component_set.model.DoesNotExist:
                        pass
                raise
            return component

    @property
    def all_glossaries(self) -> list[Component]:
        """All configured glossary components, including restricted ones."""
        version = self.glossary_automaton_cache_version
        cached = self._all_glossaries_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        result = list(
            self.get_child_components_filter(lambda qs: qs.filter(is_glossary=True))
        )
        self._all_glossaries_cache = (version, result)
        return result

    @property
    def glossaries(self) -> list[Component]:
        """Unrestricted glossaries active for project-wide use."""
        version = self.glossary_automaton_cache_version
        cached = self._glossaries_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        result = list(
            self.get_child_components_filter(
                lambda qs: qs.filter(is_glossary=True, restricted=False)
            )
        )
        self._glossaries_cache = (version, result)
        return result

    def invalidate_glossary_cache(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.glossary.models import (
            clear_glossary_automaton_cache,
        )

        previous_version = self.glossary_automaton_cache_version
        self._all_glossaries_cache = None
        self._glossaries_cache = None
        self._glossary_automaton_cache = None
        clear_glossary_automaton_cache(self.pk)
        try:
            cache.incr(self.glossary_automaton_cache_key)
        except ValueError:
            cache.set(self.glossary_automaton_cache_key, time.time_ns(), None)
        tsv_cache_keys = [
            self.get_glossary_tsv_cache_key(
                source_language, language, version=previous_version
            )
            for source_language in Language.objects.filter(
                Q(component__project=self) | Q(source_workflow_settings__project=self)
            ).distinct()
            for language in self.languages
        ]
        cache.delete_many(tsv_cache_keys)

    @property
    def glossary_automaton(self) -> AhoCorasick:
        # ruff: ignore[import-outside-top-level]
        from weblate.glossary.models import get_glossary_automaton

        version = self.glossary_automaton_cache_version
        cached = self._glossary_automaton_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        result = get_glossary_automaton(self)
        self._glossary_automaton_cache = (version, result)
        return result

    @cached_property
    def glossary_automaton_cache_key(self) -> str:
        return f"project-glossary-automaton-{self.pk}"

    @property
    def glossary_automaton_cache_version(self) -> int:
        version = cache.get(self.glossary_automaton_cache_key)
        if version is None:
            version = time.time_ns()
            cache.add(self.glossary_automaton_cache_key, version, None)
            version = cache.get(self.glossary_automaton_cache_key, version)
        return version

    def get_machinery_settings(self) -> dict[str, SettingsDict]:
        from weblate.machinery.models import machinery_settings_for_project  # ruff: ignore[import-outside-top-level]

        return machinery_settings_for_project(self)

    @cached_property
    def enable_review(self) -> bool:
        return self.translation_review or self.source_review

    @transaction.atomic
    def do_lock(
        self,
        user: User,
        lock: bool = True,
        auto: bool = False,
        *,
        components: ComponentQuerySet | None = None,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.change import Change

        actionable = (
            components if components is not None else self.component_set
        ).exclude(locked=lock)
        changes = [
            component.get_lock_change(user=user, lock=lock, auto=auto)
            for component in actionable
        ]
        actionable.update(locked=lock)
        Change.objects.bulk_create(changes, batch_size=500)

    @property
    def can_add_category(self) -> bool:
        return True

    def collect_label_cleanup(self, label: Label) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.translation import Translation

        self.label_cleanups.update(
            Translation.objects.filter(unit__source_unit__labels=label).values_list(
                "pk", flat=True
            )
        )

    def cleanup_label_stats(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.tasks import update_translation_stats

        if self.label_cleanups:
            update_translation_stats.delay(sorted(self.label_cleanups))
            self.label_cleanups.clear()

    def get_existing_target_language_ids(self) -> set[int]:
        """Languages qualifying for the existing-project-language creation policy."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.translation import Translation

        translations = Translation.objects.filter(
            component__is_glossary=False
        ).exclude_source()
        own = translations.filter(component__project=self).values_list(
            "language_id", flat=True
        )
        shared = translations.filter(component__links=self).values_list(
            "language_id", flat=True
        )
        return set(own.union(shared))

    def components_user_can_add_new_language(self, user: User) -> ComponentQuerySet:
        """Return owned components available for language creation or requests."""
        # In mixed projects, regular components drive glossary language sync.
        regular_components = self.component_set.filter(is_glossary=False)
        filter_ = Q(is_glossary=True) & Q(Exists(regular_components))
        check_effective_new_lang = not user.has_perm("project.edit", self)
        if check_effective_new_lang:
            filter_ |= get_disabled_component_new_language_filter()

        return (
            self.component_set.defer_huge()
            .filter_access(user)
            .exclude(filter_)
            .prefetch()
            .order()
        )

    def needs_license(self, access_control: int | None = None) -> bool:
        """
        Whether the project components need a license.

        License is needed on publicly accessible projects when
        enforced by configuration and any licenses are available.
        """
        if access_control is None:
            access_control = self.access_control

        return (
            access_control in {Project.ACCESS_PUBLIC, Project.ACCESS_PROTECTED}
            and settings.LICENSE_REQUIRED
            and not settings.REQUIRE_LOGIN
            and (settings.LICENSE_FILTER is None or settings.LICENSE_FILTER)
        )

    @staticmethod
    def apply_hosted_tm_contribution(
        data: MutableMapping[str, Any],
        *,
        defaults: Project | None = None,
    ) -> None:
        """Keep translation memory use and contribution coupled on hosting."""
        if not settings.OFFER_HOSTING:
            return
        data["contribute_shared_tm"] = data.get(
            "use_shared_tm",
            defaults.use_shared_tm
            if defaults is not None
            else settings.DEFAULT_SHARED_TM,
        )
        data["contribute_workspace_tm"] = data.get(
            "use_workspace_tm",
            defaults.use_workspace_tm
            if defaults is not None
            else settings.DEFAULT_WORKSPACE_TM,
        )

    def get_access_control_license(
        self,
        *,
        license_value: str | None,
        inherit_license: bool | None,
        workspace: Workspace | None,
    ) -> str:
        """Return the effective project license for an access-control change."""
        if license_value is None:
            license_value = self.license
        if inherit_license is None:
            inherit_license = self.inherit_license
        if inherit_license and workspace is not None:
            return workspace.license
        return license_value

    def get_unlicensed_components_for_access(
        self,
        access_control: int,
        *,
        license_value: str | None,
        inherit_license: bool | None,
        workspace: Workspace | None,
    ) -> list[Component]:
        """Return components blocking the requested project access level."""
        if not self.needs_license(access_control):
            return []
        return self.get_unlicensed_components(
            self.get_access_control_license(
                license_value=license_value,
                inherit_license=inherit_license,
                workspace=workspace,
            )
        )

    def get_unlicensed_components(self, project_license: str) -> list[Component]:
        """Return components lacking a license under the project license."""
        categories_by_id = {
            category.pk: category for category in self.category_set.all()
        }
        category_license_cache: dict[int, str] = {}

        def get_category_license(category: Category) -> str:
            if category.pk in category_license_cache:
                return category_license_cache[category.pk]
            if category.inherit_license:
                if category.category_id is None:
                    license_value = project_license
                else:
                    license_value = get_category_license(
                        categories_by_id[category.category_id]
                    )
            else:
                license_value = category.license
            category_license_cache[category.pk] = license_value
            return license_value

        unlicensed_categories = [
            category_id
            for category_id, category in categories_by_id.items()
            if not get_category_license(category)
        ]
        components_filter = Q(inherit_license=False, license="")
        if not project_license:
            components_filter |= Q(inherit_license=True, category__isnull=True)
        if unlicensed_categories:
            components_filter |= Q(
                inherit_license=True, category_id__in=unlicensed_categories
            )
        return list(self.component_set.filter(components_filter))

    def get_commit_policy_description(self) -> str:
        if self.commit_policy == CommitPolicyChoices.WITHOUT_NEEDS_EDITING:
            return gettext(
                "Translations marked as needing editing are not written to the translation file."
            )
        if self.commit_policy == CommitPolicyChoices.APPROVED_ONLY:
            return gettext(
                "For languages with reviews enabled, only approved translations "
                "are written to the translation file."
            )
        return ""
