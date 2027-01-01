# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Project level backups."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import stat
import warnings
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime
from functools import cached_property, partial
from io import BytesIO
from itertools import batched
from operator import itemgetter
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Literal,
    TypedDict,
    TypeVar,
    cast,
    overload,
)
from zipfile import ZipFile, ZipInfo

from django.conf import settings
from django.contrib.staticfiles.storage import HashedFilesMixin, staticfiles_storage
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.files import File
from django.core.validators import MaxLengthValidator
from django.db import transaction
from django.db.models import Exists, F, Field, Model, OuterRef, Prefetch
from django.db.models.fields.files import FieldFile
from django.db.models.signals import pre_save
from django.utils import timezone
from django.utils.timezone import make_aware
from django.utils.translation import gettext
from packaging.version import InvalidVersion, Version
from weblate_schemas import load_schema, validate_schema

from weblate.auth.audit import audit_team_changes
from weblate.auth.bots import InternalBot, internal_bot_names
from weblate.auth.invitations import create_team_invitation
from weblate.auth.models import (
    AutoGroup,
    Group,
    Invitation,
    Role,
    TeamMembership,
    User,
    get_anonymous,
)
from weblate.auth.utils import (
    TeamNameAllocator,
    get_team_rename_warnings,
    validate_team_assignable_user,
)
from weblate.checks.models import Check
from weblate.formats.ttkit import ZeroCLDRPluralMixin
from weblate.lang.models import Language, Plural
from weblate.memory.models import Memory, MemoryDict, MemoryScope
from weblate.memory.utils import CATEGORY_FILE, CATEGORY_PRIVATE_OFFSET
from weblate.screenshots.models import Screenshot, schedule_unused_screenshot_check
from weblate.screenshots.ocr import schedule_ocr
from weblate.screenshots.utils import normalize_screenshot_filename
from weblate.trans import defaults
from weblate.trans.actions import ActionEvents
from weblate.trans.defines import CATEGORY_DEPTH
from weblate.trans.file_format_params import FILE_FORMATS_PARAMS
from weblate.trans.inherited_settings import (
    INHERITABLE_COMPONENT_FLAGS,
    INHERITABLE_COMPONENT_SETTINGS,
)
from weblate.trans.models import (
    BackupAuthorClaim,
    BackupAuthorVote,
    Category,
    Change,
    Comment,
    Component,
    Label,
    PendingUnitChange,
    Project,
    SavedSearch,
    Suggestion,
    Translation,
    Unit,
    Vote,
)
from weblate.trans.models.saved_search import MAX_SAVED_SEARCHES
from weblate.utils.change_origin import acting_user_context
from weblate.utils.data import data_path
from weblate.utils.files import REPO_TEMP_DIRNAME, remove_tree
from weblate.utils.forms import QueryField
from weblate.utils.hash import checksum_to_hash, hash_to_checksum
from weblate.utils.markdown import resolve_mentions
from weblate.utils.validators import validate_filename
from weblate.utils.version import VERSION
from weblate.utils.zip import (
    ZipExtractionBudget,
    ZipSafetyError,
    ZipSafetyLimits,
    extract_zip_member,
    iter_safe_zip_members,
    validate_zip_member_path,
)
from weblate.utils.zip import (
    validate_zip_members as validate_safe_zip_members,
)
from weblate.vcs.base import (
    RepositoryCommandError,
    RepositoryError,
    RepositoryInternalError,
    is_valid_revision_hash,
)
from weblate.vcs.git import GitRepository
from weblate.vcs.models import VCS_REGISTRY
from weblate.vcs.params import VCS_PARAMS
from weblate.vcs.permissions import user_can_use_integration_in_workspace
from weblate.vcs.worktree import GitUpdateWorktree

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from django.core.files.storage import Storage

    from weblate.billing.models import Billing
    from weblate.vcs.base import Repository
    from weblate.workspaces.models import Workspace

warnings.filterwarnings("error", module="zipfile")

ModelT = TypeVar("ModelT", bound="Model")
PROJECTBACKUP_PREFIX = "projectbackups"
TRANSLATION_REVISION_RE = re.compile(
    r"(?:[0-9a-f]{40}(?::[0-9]+)?(?:,[0-9a-f]{40}){0,2})?"
)
BackupValue = str | int | bool | dict[str, Any] | list[Any] | None
PROJECT_BACKUP_FIELDS = (
    "public_sharing",
    "use_workspace_tm",
    "contribute_workspace_tm",
    "autoclean_tm",
    "enforced_2fa",
    "commit_policy",
    "check_flags",
    *INHERITABLE_COMPONENT_SETTINGS,
    *INHERITABLE_COMPONENT_FLAGS,
)
COMPONENT_BACKUP_FIELDS = (
    "glossary_term_review",
    "hide_glossary_matches",
    "contribute_project_tm",
    "file_format_params",
    "vcs_params",
    "screenshot_filemask",
    "key_filter",
    "secondary_language",
    "repoweb_translations",
    "push_on_update",
    *INHERITABLE_COMPONENT_FLAGS,
)
CATEGORY_BACKUP_FIELDS = (
    "check_flags",
    *INHERITABLE_COMPONENT_SETTINGS,
    *INHERITABLE_COMPONENT_FLAGS,
)
LEGACY_BACKUPS_FORMAT_MIGRATION_MAPPING: dict[
    str, tuple[str, dict[str, str | int | bool | None]]
] = {
    # "old-format": ("new-format", {"new-format-params": "value"}),
    "csv": (
        "csv",
        {"csv_encoding": "auto"},
    ),
    "csv-multi-utf-8": (
        "csv-multi",
        {"csv_encoding": "utf-8"},
    ),
    "csv-simple": (
        "csv-simple",
        {"csv_simple_encoding": "auto"},
    ),
    "csv-simple-iso": (
        "csv-simple",
        {"csv_simple_encoding": "iso-8859-1"},
    ),
    "csv-simple-utf-8": (
        "csv-simple",
        {"csv_simple_encoding": "utf-8"},
    ),
    "csv-utf-8": (
        "csv",
        {"csv_encoding": "utf-8"},
    ),
    "gwt": (
        "gwt",
        {"gwt_encoding": "utf-8"},
    ),
    "gwt-iso": (
        "gwt",
        {"gwt_encoding": "iso-8859-1"},
    ),
    "apple-xliff": ("apple-xliff", {"xml_whitespace_handling": "standard"}),
    "plainxliff": (
        "xliff",
        {"xliff_placeables": "plain", "xml_whitespace_handling": "standard"},
    ),
    "poxliff": ("poxliff", {"xml_whitespace_handling": "standard"}),
    "properties": (
        "properties",
        {"properties_encoding": "iso-8859-1"},
    ),
    "properties-utf8": (
        "properties",
        {"properties_encoding": "utf-8"},
    ),
    "properties-utf16": (
        "properties",
        {"properties_encoding": "utf-16"},
    ),
    "strings": (
        "strings",
        {"strings_encoding": "utf-16"},
    ),
    "strings-utf8": (
        "strings",
        {"strings_encoding": "utf-8"},
    ),
    "xliff": (
        "xliff",
        {"xliff_placeables": "placeables", "xml_whitespace_handling": "standard"},
    ),
    "xliff2": (
        "xliff2",
        {"xliff_placeables": "plain", "xml_whitespace_handling": "standard"},
    ),
    "xwiki-page-properties": (
        "xwiki-page-properties",
        {"properties_encoding": "utf-8"},
    ),
    "xliff2-placeables": (
        "xliff2",
        {"xliff_placeables": "placeables", "xml_whitespace_handling": "standard"},
    ),
}
LEGACY_XLIFF_IDENTITY_FORMATS = frozenset(
    {"apple-xliff", "poxliff", "xliff", "xliff2"},
)


def get_project_backup_download_storage() -> Storage:
    return staticfiles_storage


def get_project_backup_download_url(name: str) -> str:
    storage = get_project_backup_download_storage()
    if isinstance(storage, HashedFilesMixin):
        return super(HashedFilesMixin, storage).url(name)
    return storage.url(name)


def backup_uses_xliff_format_params(backup_version: str | None) -> bool:
    if backup_version is None:
        return False
    try:
        return Version(backup_version).release[:2] >= (2026, 10)
    except InvalidVersion:
        return False


class BackupListDict(TypedDict):
    name: str
    path: str
    timestamp: datetime
    size: int


def list_backups(project_id: Project | int | str) -> list[BackupListDict]:
    if isinstance(project_id, Project):
        project_id = project_id.pk
    backup_dir = data_path(PROJECTBACKUP_PREFIX) / f"{project_id}"
    if not backup_dir.exists():
        return []
    result: list[BackupListDict] = [
        {
            "name": entry.name,
            "path": entry.as_posix(),
            "timestamp": make_aware(
                datetime.fromtimestamp(int(entry.name.split(".")[0]))  # ruff: ignore[call-datetime-fromtimestamp]
            ),
            "size": entry.stat().st_size,
        }
        for entry in backup_dir.glob("*.zip")
    ]
    return sorted(result, key=itemgetter("timestamp"), reverse=True)


def format_backup_error(error: Exception) -> list[str]:
    """Present validation messages with archive paths instead of Python reprs."""
    if not isinstance(error, ValidationError):
        return [str(error)]
    if not hasattr(error, "error_dict"):
        return error.messages
    return [
        message if path == NON_FIELD_ERRORS else f"{path}: {message}"
        for path, errors in error.error_dict.items()
        for item in errors
        for message in item.messages
    ]


class SkippedTranslation(TypedDict):
    component: str
    language: str
    code: str
    filename: str
    kept_code: str
    kept_filename: str
    units: int
    comments: int
    checks: int
    votes: int
    suggestions: int
    pending: int
    screenshots: int


class ProjectBackup:
    COMPONENTS_PREFIX = "components/"
    VCS_PREFIX = "vcs/"
    VCS_PREFIX_LEN = len(VCS_PREFIX)
    IMPORT_BATCH_SIZE = 2000
    MAX_ARCHIVE_MEMBERS = defaults.DEFAULT_PROJECT_BACKUP_IMPORT_MAX_MEMBERS
    # Per-entry limits reject suspiciously high compression ratios, while the
    # total uncompressed limit constrains low-compression archives as a whole.
    MAX_COMPRESSED_ENTRY_SIZE = (
        defaults.DEFAULT_PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE
    )
    MIN_COMPRESSED_RATIO_SIZE = defaults.DEFAULT_PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE
    MAX_COMPRESSED_ENTRY_RATIO = (
        defaults.DEFAULT_PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO
    )
    MAX_TOTAL_UNCOMPRESSED_SIZE = (
        defaults.DEFAULT_PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE
    )
    MAX_JSON_OBJECT_SIZE = defaults.DEFAULT_PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE
    JSON_OBJECT_OVERHEAD = 256
    JSON_VALUE_OVERHEAD = 64

    def __init__(self, filename: str = "", *, fileio: BinaryIO | None = None) -> None:
        self.data: dict[str, Any] = {}
        self.filename = filename
        self.fileio = fileio
        self.timestamp = timezone.now()
        self.validated = False
        self.project: Project | None = None
        self.project_schema = load_schema("weblate-backup.schema.json")
        self.component_schema = load_schema("weblate-component.schema.json")
        comment_schema = self.component_schema["properties"]["units"]["items"][
            "properties"
        ]["comments"]["items"]
        self.comment_fields = self.extend_fields(
            comment_schema["required"], "classification"
        )
        self.languages_cache: dict[str, Language] = {}
        self.validation_languages_cache: dict[str, Language | str] | None = None
        self.validated_languages: dict[tuple[str, bool], Language] = {}
        self.labels_map: dict[str, Label] = {}
        self.user_cache: dict[str, User] = {}
        self.restore_actor: User | None = None
        self.author_claims: dict[str, BackupAuthorClaim] = {}
        self.author_claims_by_user: dict[int, BackupAuthorClaim] = {}
        self.unmapped_usernames: set[str] = set()
        self.conflicting_bot_names: set[str] = set()
        self.pending_usernames: set[str] = set()
        self.components_cache: dict[str, Component] = {}
        self.categories_cache: dict[str, Category] = {}
        self.roles_cache: dict[str, Role] = {}
        self.components_made_public: list[str] = []
        self.public_only_restore = False
        self.duplicate_errors: list[str] = []
        self.duplicate_targets: dict[str, dict[int, SkippedTranslation]] = {}
        self.skipped_components: list[str] = []
        self.skipped_teams: list[str] = []
        self.omitted_limited_admins = False
        self.renamed_teams: list[tuple[str, str]] = []
        self.skipped_parameters: list[tuple[str, str, str, bool]] = []
        self.component_data: dict[str, dict[str, Any]] = {}
        self.memory_data: list[dict[str, Any]] = []
        self.memory_loaded = False
        self.json_object_size = 0
        self.category_paths: set[str] = set()
        self.component_full_slugs: set[str] = set()
        self.component_slug_siblings: set[tuple[str, str]] = set()
        self.component_slugs_by_length: list[str] = []
        self.component_repo_links: set[str] = set()
        self.component_vcs: dict[str, type[Repository] | None] = {}
        self.repositories_with_worktree_files: set[str] = set()
        self.restored_repositories: set[str] = set()
        self.label_names: set[str] = set()
        self.name_siblings: set[tuple[str, str]] = set()
        self.path_siblings: set[tuple[str, str]] = set()
        self.validation_project: Project | None = None
        self.created_media: list[tuple[Storage, str]] = []
        # Project.set_language_team field was migrated to file format parameters after 5.17
        self.set_language_team_project: bool = False

    @staticmethod
    def full_slug_without_project(obj: Component | Category) -> str:
        """Return the full slug for a component or category without the project slug."""
        parts = obj.get_url_path()
        return "/".join(parts[1:])

    def validate_data(self) -> None:
        if (
            isinstance(self.data, dict)
            and isinstance(searches := self.data.get("saved_searches"), list)
            and len(searches) > MAX_SAVED_SEARCHES
        ):
            raise ValidationError(
                {
                    "saved_searches": [
                        gettext("The backup contains too many saved searches.")
                    ]
                }
            )
        validate_schema(self.data, "weblate-backup.schema.json")

    @staticmethod
    def contextualize_validation_error(
        error: ValidationError, path: str
    ) -> ValidationError:
        if not hasattr(error, "message_dict"):
            return ValidationError({path: error.messages})
        return ValidationError(
            {
                (
                    path
                    if name == NON_FIELD_ERRORS
                    else f"{path}.{name}"
                    if path
                    else name
                ): messages
                for name, messages in error.message_dict.items()
            }
        )

    @classmethod
    def validate_model_data(
        cls,
        model: type[ModelT],
        data: Mapping[str, Any],
        path: str,
        *,
        exclude: frozenset[str] = frozenset(),
        allow_blank: frozenset[str] = frozenset(),
        overrides: Mapping[str, Any] | None = None,
        model_clean: bool = False,
    ) -> ModelT:
        """Validate serialized values on an unsaved destination model."""
        kwargs = {name: value for name, value in data.items() if name not in exclude}
        kwargs.update(overrides or {})
        try:
            instance = model(**kwargs)
        except (TypeError, ValueError) as error:
            raise ValidationError({path: [str(error)]}) from error

        # Relations are resolved separately from the archive graph. Fields absent
        # from older backup formats retain their model defaults without making an
        # otherwise compatible backup fail current validation. Empty values listed
        # in allow_blank are valid stored data or synthesized later by the restore.
        # ruff: ignore[private-member-access]
        field_exclude = {
            field.name
            for field in model._meta.fields
            if field.is_relation or field.name not in kwargs
        }
        field_exclude.update(exclude)
        field_exclude.update(
            name for name in allow_blank if data.get(name) in Field.empty_values
        )
        try:
            if model_clean:
                instance.full_clean(
                    exclude=field_exclude,
                    validate_unique=False,
                    validate_constraints=False,
                )
            else:
                instance.clean_fields(exclude=field_exclude)
        except ValidationError as error:
            raise cls.contextualize_validation_error(error, path) from error
        return instance

    @staticmethod
    def validate_checksum(value: object, path: str) -> int:
        """Validate the serialized 64-bit checksum and return its integer value."""
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{16}", value) is None:
            raise ValidationError(
                {
                    path: [
                        gettext(
                            "The checksum has to be exactly 16 hexadecimal characters."
                        )
                    ]
                }
            )
        try:
            return checksum_to_hash(value)
        except (OverflowError, ValueError) as error:
            raise ValidationError(
                {path: [gettext("The checksum is invalid.")]}
            ) from error

    def resolve_validation_language(self, code: str) -> Language:
        """Resolve archive language codes from one read-only database snapshot."""
        if self.validation_languages_cache is None:
            self.validation_languages_cache = Language.objects.build_fuzzy_get_cache()
        cache = self.validation_languages_cache
        language = Language.objects.fuzzy_get(code, cache=cache)
        if isinstance(language, Language):
            return language
        return Language.objects.auto_create(language, create=False, cache=cache)

    def validate_language(
        self, code: str, path: str, *, file_code: bool = False
    ) -> Language:
        """Resolve a language as restore would, without creating database rows."""
        # ruff: ignore[private-member-access]
        code_field = Language._meta.get_field("code")
        if (code, file_code) in self.validated_languages:
            return self.validated_languages[code, file_code]
        try:
            # Keep the raw length bound even when allowing file aliases.
            MaxLengthValidator(cast("int", code_field.max_length))(code)
            if not file_code:
                code_field.clean(code, None)
            language = self.resolve_validation_language(code)
            # File codes can use aliases such as Android's b+zh+Hant+HK.
            # Validate the resolved code before restore can create it.
            code_field.clean(language.code, None)
        except (TypeError, ValueError, ValidationError) as error:
            if isinstance(error, ValidationError):
                messages = error.messages
            else:
                messages = [str(error)]
            raise ValidationError({path: messages}) from error
        self.validated_languages[code, file_code] = language
        return language

    def validate_categories(
        self,
        categories: list[dict[str, Any]],
        *,
        parent: str = "",
        depth: int = 1,
        path_prefix: str = "categories",
        paths: set[str] | None = None,
        names: set[tuple[str, str]] | None = None,
        siblings: set[tuple[str, str]] | None = None,
    ) -> tuple[set[str], set[tuple[str, str]]]:
        if paths is None:
            paths = set()
        if siblings is None:
            siblings = set()
        if names is None:
            names = set()
        if categories and depth > CATEGORY_DEPTH:
            raise ValidationError(
                {path_prefix: [gettext("Too deep nesting of categories!")]}
            )
        for index, category in enumerate(categories):
            path = f"{path_prefix}[{index}]"
            self.validate_model_data(
                Category,
                category,
                path,
                exclude=frozenset({"categories", "secondary_language"}),
            )
            if secondary := category.get("secondary_language"):
                self.validate_language(secondary, f"{path}.secondary_language")
            sibling = (parent, category["slug"])
            if sibling in siblings:
                raise ValidationError(
                    {f"{path}.slug": [gettext("Duplicate category or component slug.")]}
                )
            siblings.add(sibling)
            name_sibling = (parent, category["name"])
            if name_sibling in names:
                raise ValidationError(
                    {f"{path}.name": [gettext("Duplicate category or component name.")]}
                )
            names.add(name_sibling)
            full_slug = f"{parent}/{category['slug']}" if parent else category["slug"]
            if full_slug in paths:
                raise ValidationError(
                    {f"{path}.slug": [gettext("Duplicate category slug.")]}
                )
            paths.add(full_slug)
            self.validate_categories(
                category["categories"],
                parent=full_slug,
                depth=depth + 1,
                path_prefix=f"{path}.categories",
                paths=paths,
                names=names,
                siblings=siblings,
            )
        return paths, siblings

    def validate_project_objects(
        self,
        *,
        target_project_name: str | None = None,
        target_project_slug: str | None = None,
    ) -> None:
        project = self.data["project"]
        self.validation_project = self.validate_model_data(
            Project,
            project,
            "project",
            exclude=frozenset({"secondary_language", "set_language_team"}),
            overrides={
                "name": (
                    project["name"]
                    if target_project_name is None
                    else target_project_name
                ),
                "slug": (
                    project["slug"]
                    if target_project_slug is None
                    else target_project_slug
                ),
            },
            model_clean=True,
        )
        if target_project_slug is not None:
            try:
                self.validation_project.validate_slug_unique()
            except ValidationError as error:
                raise self.contextualize_validation_error(error, "project") from error
        # Component.clean_model_settings() skips validation without a project
        # primary key. This sentinel keeps validation database-free while
        # allowing it to reuse project-dependent model invariants.
        self.validation_project.pk = -1
        if secondary := project.get("secondary_language"):
            self.validate_language(secondary, "project.secondary_language")

        labels: set[str] = set()
        for index, label in enumerate(self.data["labels"]):
            self.validate_model_data(Label, label, f"labels[{index}]")
            if label["name"] in labels:
                raise ValidationError(
                    {f"labels[{index}].name": [gettext("Duplicate label name.")]}
                )
            labels.add(label["name"])

        self.category_paths, self.path_siblings = self.validate_categories(
            self.data.get("categories", []), names=self.name_siblings
        )
        self.label_names = labels

        saved_searches: set[str] = set()
        query_field = QueryField(required=True)
        for index, search in enumerate(self.data.get("saved_searches", [])):
            path = f"saved_searches[{index}]"
            self.validate_model_data(SavedSearch, search, path)
            try:
                query_field.clean(search["query"])
            except ValidationError as error:
                raise ValidationError({f"{path}.query": error.messages}) from error
            if search["name"] in saved_searches:
                raise ValidationError(
                    {f"{path}.name": [gettext("Duplicate saved search name.")]}
                )
            saved_searches.add(search["name"])

        for index, team in enumerate(self.data.get("teams", [])):
            path = f"teams[{index}]"
            self.validate_model_data(
                Group,
                team,
                path,
                exclude=frozenset(
                    {
                        "admins",
                        "autogroups",
                        "components",
                        "languages",
                        "members",
                        "roles",
                    }
                ),
            )
            for autogroup_index, match in enumerate(team["autogroups"]):
                self.validate_model_data(
                    AutoGroup,
                    {"match": match},
                    f"{path}.autogroups[{autogroup_index}]",
                )
            for language_index, code in enumerate(team["languages"]):
                self.validate_language(code, f"{path}.languages[{language_index}]")
            for member_index, member in enumerate(team["members"]):
                if isinstance(member, str):
                    continue
                for language_index, code in enumerate(member["limit_languages"]):
                    self.validate_language(
                        code,
                        f"{path}.members[{member_index}].limit_languages[{language_index}]",
                    )

    def validate_memory_objects(self, data: list[dict[str, Any]]) -> None:
        for index, item in enumerate(data):
            path = f"memory[{index}]"
            self.validate_model_data(
                Memory,
                item,
                path,
                exclude=frozenset({"category", "source_language", "target_language"}),
            )
            self.validate_language(item["source_language"], f"{path}.source_language")
            self.validate_language(item["target_language"], f"{path}.target_language")

    def backup_value(self, value: object) -> BackupValue:
        if isinstance(value, Language):
            return value.code
        if isinstance(value, Plural):
            return self.backup_object(
                value,
                self.component_schema["properties"]["translations"]["items"][
                    "properties"
                ]["plural"]["required"],
            )
        if isinstance(value, Unit):
            return value.checksum
        if isinstance(value, User):
            return value.username
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, FieldFile):
            return os.path.basename(value.name)  # type: ignore[type-var]
        if value is None or isinstance(value, str | int | bool):
            return value
        if isinstance(value, dict):
            return cast("dict[str, Any]", value)
        if isinstance(value, list):
            return cast("list[Any]", value)
        return cast("BackupValue", value)

    def backup_property(
        self,
        obj: ModelT,
        field: str,
        extras: Mapping[str, Callable[[ModelT], object]] | None = None,
    ) -> BackupValue:
        if extras and field in extras:
            return self.backup_value(extras[field](obj))
        return self.backup_value(getattr(obj, field))

    def backup_object(
        self,
        obj: ModelT,
        properties: list[str],
        extras: Mapping[str, Callable[[ModelT], object]] | None = None,
    ) -> dict[str, BackupValue]:
        return {field: self.backup_property(obj, field, extras) for field in properties}

    @staticmethod
    def extend_fields(fields: list[str], *extra_fields: str) -> list[str]:
        return list(dict.fromkeys((*fields, *extra_fields)))

    def import_inherited_settings(self, kwargs: dict[str, Any]) -> None:
        for field in INHERITABLE_COMPONENT_FLAGS:
            kwargs.setdefault(field, False)
        if "secondary_language" in kwargs and kwargs["secondary_language"] is not None:
            kwargs["secondary_language"] = self.import_language(
                kwargs["secondary_language"]
            )

    @staticmethod
    def migrate_component_vcs_settings(component: dict[str, Any]) -> None:
        """Convert version control settings used by older component backups."""
        if component["vcs"] == "git-force-push":
            component["vcs"] = "git"
            component.setdefault("vcs_params", {})["git_force_push"] = True

    def prepare_component_parameters(
        self, component: dict[str, Any], filename: str
    ) -> None:
        """Migrate and validate parameters after structural schema validation."""
        self.migrate_component_vcs_settings(component)
        self.migrate_component_file_format_params(
            component, backup_version=self.data["metadata"].get("version")
        )
        for name, registry, scope in (
            ("vcs_params", VCS_PARAMS, component["vcs"]),
            ("file_format_params", FILE_FORMATS_PARAMS, component["file_format"]),
        ):
            params = component.get(name, {})
            known = {param.name: param for param in registry}
            for key, value in list(params.items()):
                param = known.get(key)
                if param is None or not param.supports_scope(scope):
                    del params[key]
                    self.skipped_parameters.append((filename, name, key, param is None))
                    continue
                try:
                    param().validate_stored_value(value)
                except ValidationError as error:
                    raise ValidationError(
                        {f"{filename}.component.{name}.{key}": error.messages}
                    ) from error

    @staticmethod
    def migrate_component_file_format_params(
        component: dict[str, Any], *, backup_version: str | None = None
    ) -> None:
        """
        Convert file format settings used by older component backups.

        This replicates the logic in migrations files but for the backups format.
        """
        # json_sort_keys was a boolean in backups before 2026.9
        if (
            "file_format_params" in component
            and "json_sort_keys" in component["file_format_params"]
        ):
            json_sort_keys = component["file_format_params"]["json_sort_keys"]
            if isinstance(json_sort_keys, bool):
                json_sort_keys = "case_sensitive" if json_sort_keys is True else "none"
                component["file_format_params"]["json_sort_keys"] = json_sort_keys

        # Migrate file format params for legacy formats
        file_format = component["file_format"]
        if file_format not in LEGACY_BACKUPS_FORMAT_MIGRATION_MAPPING:
            return

        # Skip backup already using XLIFF file format parameters
        if (
            file_format in LEGACY_XLIFF_IDENTITY_FORMATS
            and backup_uses_xliff_format_params(backup_version)
        ):
            return

        new_file_format, migrate_params = LEGACY_BACKUPS_FORMAT_MIGRATION_MAPPING[
            file_format
        ]

        component["file_format"] = new_file_format
        file_format_params = migrate_params | component.setdefault(
            "file_format_params", {}
        )
        component["file_format_params"] = file_format_params

    def backup_m2m_flat(self, obj: Model, relation: str, field: str) -> list:
        """Backup a many to many relation using a unique identifying field of the related object."""
        return list(getattr(obj, relation).values_list(field, flat=True))

    def backup_teams(self, project: Project) -> list[dict]:
        extras: dict[str, Callable] = {}
        for schema_name, relation, field in [
            ("roles", "roles", "name"),
            ("languages", "languages", "code"),
            ("admins", "admins", "username"),
            ("autogroups", "autogroup_set", "match"),
        ]:
            extras[schema_name] = partial(
                self.backup_m2m_flat,
                relation=relation,
                field=field,
            )
        extras["components"] = lambda obj: [
            self.full_slug_without_project(c) for c in obj.components.all()
        ]
        extras["members"] = self.backup_team_members

        return [
            self.backup_object(
                group,
                self.extend_fields(
                    self.project_schema["properties"]["teams"]["items"]["required"],
                    "internal",
                ),
                extras,
            )
            for group in project.defined_groups.order_by("pk")
        ]

    @staticmethod
    def backup_team_members(group: Group) -> list[str | dict[str, Any]]:
        result: list[str | dict[str, Any]] = []
        memberships = (
            group.memberships.select_related("user")
            .prefetch_related(
                Prefetch("limit_languages", queryset=Language.objects.only("code"))
            )
            .order_by("user__username")
        )
        for membership in memberships:
            limit_languages = sorted(
                language.code for language in membership.limit_languages.all()
            )
            if limit_languages:
                result.append(
                    {
                        "username": membership.user.username,
                        "limit_languages": limit_languages,
                    }
                )
            else:
                result.append(membership.user.username)
        return result

    def backup_memory(self, project: Project) -> list[MemoryDict]:
        project_scope = MemoryScope.objects.using("default").filter(
            memory_id=OuterRef("pk"),
            project_id=project.pk,
            scope__in=(MemoryScope.SCOPE_PROJECT, MemoryScope.SCOPE_PROJECT_FILE),
        )
        memory = (
            Memory.objects.using("default")
            .alias(has_project_scope=Exists(project_scope))
            .filter(has_project_scope=True)
            .prefetch_scopes()
            .order_by("id")
        )
        automatic_category = CATEGORY_PRIVATE_OFFSET + project.pk
        result: list[MemoryDict] = []
        for item in memory.iterator(self.IMPORT_BATCH_SIZE):
            project_scope_types = {
                scope.scope
                for scope in item.get_scope_list()
                if scope.project_id == project.pk
            }
            if MemoryScope.SCOPE_PROJECT in project_scope_types:
                result.append(item.as_dict(category=automatic_category))
            if MemoryScope.SCOPE_PROJECT_FILE in project_scope_types:
                result.append(item.as_dict(category=CATEGORY_FILE))
        return result

    def backup_categories(
        self, obj: Project | Category
    ) -> list[dict[str, BackupValue]]:
        if isinstance(obj, Project):
            categories = obj.category_set.filter(category=None)
        else:
            categories = obj.category_set.all()
        category_fields = self.extend_fields(
            self.project_schema["$defs"]["category"]["required"],
            *CATEGORY_BACKUP_FIELDS,
        )
        return [
            self.backup_object(
                category,
                category_fields,
                {"categories": self.backup_categories},
            )
            for category in categories
        ]

    def backup_data(self, project: Project) -> None:
        self.project = project
        project_fields = self.extend_fields(
            self.project_schema["properties"]["project"]["required"],
            *PROJECT_BACKUP_FIELDS,
        )
        project_extras: dict[str, Callable[[Project], object]] = {
            field: partial(Project.get_effective_setting, field=field)
            for field in INHERITABLE_COMPONENT_SETTINGS
        }
        # Restore validates a single project list. Keep the project's own
        # settings if including workspace defaults would make it invalid.
        if project.effective_check_flags.fits_single_list():
            project_extras["check_flags"] = lambda obj: (
                obj.effective_check_flags.format()
            )
        self.data = {
            "metadata": {
                "version": VERSION,
                "server": settings.SITE_TITLE,
                "domain": settings.SITE_DOMAIN.rsplit(":", 1)[0],
                "timestamp": self.timestamp.isoformat(),
            },
            "project": self.backup_object(project, project_fields, project_extras),
            "labels": [
                {"name": label.name, "color": label.color}
                for label in project.label_set.all()
            ],
            "categories": self.backup_categories(project),
            "teams": self.backup_teams(project),
            "saved_searches": [
                {
                    "name": search.name,
                    "query": search.query,
                    "description": search.description,
                }
                for search in project.savedsearch_set.order()
            ],
        }

        # Make sure generated backup data is correct
        self.validate_data()

    def backup_dir(
        self,
        backupzip: ZipFile,
        directory: str,
        target: str,
        *,
        metadata_dir_name: str | None = None,
    ) -> None:
        """Backup single directory to specified target in zip."""

        def onerror(error: OSError) -> None:
            if not isinstance(error, FileNotFoundError):
                raise error

        for folder, subfolders, filenames in os.walk(directory, onerror=onerror):
            is_root = folder == directory
            is_git_metadata = folder == os.path.join(directory, ".git")
            subfolders[:] = [
                name
                for name in subfolders
                if (
                    name.casefold() not in {".hg", ".git"}
                    or (is_root and name == metadata_dir_name)
                )
                and not (is_git_metadata and name in {REPO_TEMP_DIRNAME, "worktrees"})
            ]
            for filename in filenames:
                if filename.casefold() in {".hg", ".git"}:
                    continue
                path = os.path.join(folder, filename)
                # zipfile does not support storing symlinks, it dereferences them
                if os.path.islink(path):
                    continue
                archive_path = os.path.join(target, os.path.relpath(path, directory))
                backupzip.write(path, archive_path)

    def backup_json(self, backupzip: ZipFile, data: dict | list, target: str) -> None:
        with backupzip.open(target, "w") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))

    def generate_filename(self, project: Project) -> None:
        # Create directory
        backup_dir = data_path(PROJECTBACKUP_PREFIX) / f"{project.pk}"
        backup_dir.mkdir(parents=True, exist_ok=True)

        # Create README.txt
        backup_info = backup_dir / "README.txt"
        if not backup_info.exists():
            with backup_info.open("w") as handle:
                handle.write(f"# Weblate project backups for {project.name}\n")
                handle.write(f"slug={project.slug}\n")
                handle.write(f"web={project.web}\n")
                handle.writelines(
                    f"billing={billing.id}\n" for billing in project.billings
                )

        # Find unused timestamp
        timestamp = int(self.timestamp.timestamp())
        while (filename := backup_dir / f"{timestamp}.zip").exists() or (
            backup_dir / f"{timestamp}.zip.part"
        ).exists():
            timestamp += 1

        self.filename = filename.as_posix()

    @property
    def relative_filename(self) -> str:
        return (
            Path(self.filename).relative_to(data_path(PROJECTBACKUP_PREFIX)).as_posix()
        )

    def backup_component(self, backupzip: ZipFile, component: Component) -> None:
        from weblate.glossary.models import GlossaryTermProposal  # ruff: ignore[import-outside-top-level]

        component_config_schema = self.component_schema["properties"]["component"]
        component_fields = self.extend_fields(
            component_config_schema["required"], *COMPONENT_BACKUP_FIELDS
        )
        proposals = GlossaryTermProposal.objects.filter(component=component)
        data: dict = {
            "component": self.backup_object(
                component,
                component_fields,
            ),
            "translations": [
                self.backup_object(
                    translation,
                    self.component_schema["properties"]["translations"]["items"][
                        "required"
                    ],
                )
                for translation in component.translation_set.iterator()
            ],
            "units": [
                self.backup_object(
                    unit,
                    self.component_schema["properties"]["units"]["items"]["required"],
                    extras={
                        "id_hash": lambda obj: obj.checksum,
                        "comments": lambda obj: [
                            self.backup_object(
                                comment,
                                self.comment_fields,
                            )
                            for comment in obj.comment_set.prefetch_related("user")
                        ],
                        "suggestions": lambda obj: [
                            self.backup_object(
                                suggestion,
                                self.component_schema["properties"]["units"]["items"][
                                    "properties"
                                ]["suggestions"]["items"]["required"],
                                extras={
                                    "votes": lambda obj: [
                                        self.backup_object(
                                            vote,
                                            self.component_schema["properties"][
                                                "units"
                                            ]["items"]["properties"]["suggestions"][
                                                "items"
                                            ]["properties"]["votes"]["items"][
                                                "required"
                                            ],
                                        )
                                        for vote in Vote.objects.filter(
                                            suggestion=obj
                                        ).select_related("user")
                                    ],
                                },
                            )
                            for suggestion in obj.suggestion_set.prefetch_related(
                                "user"
                            )
                        ],
                        "checks": lambda obj: [
                            self.backup_object(
                                check,
                                self.component_schema["properties"]["units"]["items"][
                                    "properties"
                                ]["checks"]["items"]["required"],
                            )
                            for check in obj.check_set.all()
                        ],
                        "labels": lambda obj: list(
                            obj.labels.values_list("name", flat=True)
                        ),
                    },
                )
                for unit in Unit.objects.filter(
                    translation__component=component
                ).iterator()
            ],
            "pending_unit_changes": [
                self.backup_object(
                    pending_unit_change,
                    self.component_schema["properties"]["pending_unit_changes"][
                        "items"
                    ]["required"],
                    extras={
                        "unit_id_hash": lambda obj: obj.unit.checksum,
                        "translation_id": lambda obj: obj.unit.translation_id,
                    },
                )
                for pending_unit_change in PendingUnitChange.objects.for_component(
                    component, apply_filters=False
                )
                .prefetch_related("unit", "author")
                .iterator(2000)
            ],
        }
        pending_terms = [
            self.backup_object(
                proposal,
                [
                    "source",
                    "context",
                    "explanation",
                    "target",
                    "translation_language",
                    "another_meaning",
                    "user",
                    "timestamp",
                ],
                extras={
                    "translation_language": lambda obj: (
                        obj.target_translation.language_code
                        if obj.target_translation is not None
                        else None
                    ),
                },
            )
            for proposal in proposals.select_related(
                "user", "target_translation"
            ).order_by("pk")
        ]
        if pending_terms:
            data["glossary_term_proposals"] = pending_terms
        # component category is not a required field
        if component.category:
            data["component"]["category"] = self.full_slug_without_project(
                component.category
            )
        for field in ("local_revision", "remote_revision"):
            if not is_valid_revision_hash(data["component"][field]):
                data["component"][field] = ""
        for translation in data["translations"]:
            if TRANSLATION_REVISION_RE.fullmatch(translation["revision"]) is None:
                translation["revision"] = ""

        data["screenshots"] = screenshots = []
        for screenshot in Screenshot.objects.filter(
            translation__component=component
        ).prefetch_related("units"):
            screenshots.append(
                self.backup_object(
                    screenshot,
                    self.component_schema["properties"]["screenshots"]["items"][
                        "required"
                    ],
                    extras={
                        "units": lambda obj: [
                            hash_to_checksum(id_hash)
                            for id_hash in obj.units.values_list("id_hash", flat=True)
                        ],
                    },
                )
            )
            image_name = screenshot.image.name
            if image_name is None:
                raise ValidationError(gettext("Screenshot image is missing."))
            # Read through the storage API, remote storage backends do not
            # provide a local path.
            with (
                screenshot.image.open("rb") as source,
                backupzip.open(
                    os.path.join("screenshots", os.path.basename(image_name)),
                    "w",
                ) as output,
            ):
                copyfileobj(source, output)

        validate_schema(data, "weblate-component.schema.json")
        self.backup_json(
            backupzip,
            data,
            f"{self.COMPONENTS_PREFIX}{self.full_slug_without_project(component)}.json",
        )

        # Store VCS repo in case it is present
        if component.is_repo_link:
            return

        # Compact the repository
        # Recovery can fail on damaged metadata before maintenance can handle it.
        repository = component.repository
        lock = repository.lock
        with ExitStack() as reader:
            with lock.without_recovery(), lock:
                if (
                    isinstance(repository, GitRepository)
                    and GitUpdateWorktree(repository).publication_pending()
                ):
                    raise RepositoryInternalError(
                        1, "repository_branch_update_backup_pending"
                    )
                try:
                    os.stat(component.full_path)
                except FileNotFoundError:
                    component.log_warning(
                        "skipping missing repository directory during project backup"
                    )
                    return
                try:
                    component.repository.maintenance()
                except RepositoryCommandError as error:
                    component.log_warning(
                        "repository maintenance failed during project backup: %s", error
                    )
                lock.hold_read_after_write(reader)

            # Keep the checkout stable from validation through every archive read.
            self.backup_dir(
                backupzip,
                component.full_path,
                f"{self.VCS_PREFIX}{self.full_slug_without_project(component)}",
                metadata_dir_name=component.repository.metadata_dir_name,
            )

    @transaction.atomic
    def backup_project(self, project: Project, user: User | None = None) -> None:
        """Backup whole project."""
        project.log_info("creating project backup")
        # Generate data
        self.backup_data(project)

        self.generate_filename(project)
        part_name = f"{self.filename}.part"

        # Create the zip with the content
        # Exclusive creation must succeed before registering cleanup.
        backupzip = ZipFile(part_name, "x")
        try:
            with backupzip:
                # Project data
                self.backup_json(
                    backupzip,
                    self.data,
                    "weblate-backup.json",
                )

                # Translation memory, avoid using memory_db
                self.backup_json(
                    backupzip,
                    self.backup_memory(project),
                    "weblate-memory.json",
                )

                # Components
                for component in project.component_set.iterator():
                    self.backup_component(backupzip, component)

            os.rename(part_name, self.filename)
        finally:
            Path(part_name).unlink(missing_ok=True)
        self.log_backup(project, user)

    def log_backup(self, project: Project, user: User | None = None) -> None:
        if user is None:
            user = InternalBot.BACKUP.get_user()
        project.log_info("project backup completed")
        project.change_set.create(
            action=ActionEvents.PROJECT_BACKUP,
            user=user,
            author=user,
            details={"backup_filename": self.relative_filename},
        )
        for billing in project.billings:
            self.log_backup_billing(project, billing)

    def log_backup_billing(self, project: Project, billing: Billing) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.billing.models import (
            BillingEvent,
        )

        billing.billinglog_set.create(
            event=BillingEvent.PROJECT_BACKUP,
            summary=f"Backed up project {project}",
            details={
                "backup_filename": self.relative_filename,
                "project_name": project.name,
            },
        )

    def get_restore_history_details(self) -> dict[str, BackupValue]:
        metadata = self.data["metadata"]
        details: dict[str, BackupValue] = {
            "backup_timestamp": metadata["timestamp"],
            "backup_server": metadata["server"],
            "backup_domain": metadata["domain"],
        }
        if self.skipped_components:
            details["skipped_components"] = self.skipped_components
        return details

    @staticmethod
    def get_component_backup_slug(data: dict[str, Any]) -> str:
        slug = data["slug"]
        if category := data.get("category"):
            return f"{category}/{slug}"
        return slug

    def list_components(self, zipfile: ZipFile) -> list[str]:
        return [
            name
            for name in zipfile.namelist()
            if name.startswith(self.COMPONENTS_PREFIX) and name.endswith(".json")
        ]

    @classmethod
    def is_safe_vcs_path(cls, path: str, vcs: str | type[Repository] | None) -> bool:
        normalized = path.replace("\\", "/").casefold()
        parts = PurePosixPath(normalized).parts
        repository_classes = VCS_REGISTRY.get_unfiltered_data()
        metadata_dirs = {
            repository_class.metadata_dir_name.casefold()
            for repository_class in repository_classes.values()
            if repository_class.metadata_dir_name is not None
        }
        if not isinstance(vcs, str) and vcs is not None and vcs.metadata_dir_name:
            metadata_dirs.add(vcs.metadata_dir_name.casefold())
        metadata_positions = [
            index for index, part in enumerate(parts) if part in metadata_dirs
        ]
        if not metadata_positions:
            return True
        if len(metadata_positions) != 1 or metadata_positions[0] != 0:
            return False

        repository_class = repository_classes.get(vcs) if isinstance(vcs, str) else vcs
        if (
            repository_class is None
            or repository_class.metadata_dir_name is None
            or parts[0] != repository_class.metadata_dir_name.casefold()
        ):
            return False
        return repository_class.is_safe_backup_metadata_path(parts[1:])

    def get_vcs_component(self, path: str) -> str | None:
        return next(
            (
                slug
                for slug in self.component_slugs_by_length
                if path == slug or path.startswith(f"{slug}/")
            ),
            None,
        )

    def finalize_restored_repositories(
        self, project_path: Path, extracted_repositories: set[str]
    ) -> None:
        """Verify and rebuild repository state restored from the backup."""
        if self.project is None:
            raise TypeError
        for component, repository_class in self.component_vcs.items():
            if (
                component in self.component_repo_links
                or repository_class is None
                or component not in extracted_repositories
            ):
                continue
            repository = repository_class(str(project_path / component), local=True)
            if repository.metadata_dir_name is not None:
                metadata_path = project_path / component / repository.metadata_dir_name
                try:
                    metadata_stat = metadata_path.stat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(metadata_stat.st_mode):
                    continue
            try:
                with repository.lock.without_recovery(), repository.lock:
                    repository.finalize_backup_restore()
            except RepositoryError as error:
                self.project.log_warning(
                    "could not restore repository %s from project backup: %s",
                    component,
                    error,
                )
            else:
                self.restored_repositories.add(component)

    @classmethod
    def get_limit(cls, setting_name: str, default: int) -> int:
        return int(getattr(settings, setting_name, default))

    def validate_backup_zip_member(self, info: ZipInfo) -> None:
        validate_filename(info.filename, check_prohibited=False)
        if info.is_dir() or not info.filename.startswith(self.VCS_PREFIX):
            return
        validate_zip_member_path(info.filename[self.VCS_PREFIX_LEN :])

    def validate_zip_members(self, zipfile: ZipFile) -> None:
        validate_safe_zip_members(
            zipfile,
            limits=ZipSafetyLimits(
                max_members=self.get_limit(
                    "PROJECT_BACKUP_IMPORT_MAX_MEMBERS", self.MAX_ARCHIVE_MEMBERS
                ),
                max_compressed_entry_size=self.get_limit(
                    "PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE",
                    self.MAX_COMPRESSED_ENTRY_SIZE,
                ),
                min_compressed_ratio_size=self.get_limit(
                    "PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE",
                    self.MIN_COMPRESSED_RATIO_SIZE,
                ),
                max_compressed_entry_ratio=self.get_limit(
                    "PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO",
                    self.MAX_COMPRESSED_ENTRY_RATIO,
                ),
                max_total_uncompressed_size=self.get_limit(
                    "PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE",
                    self.MAX_TOTAL_UNCOMPRESSED_SIZE,
                ),
            ),
            validate_member=self.validate_backup_zip_member,
        )

    # ruff: ignore[any-type]
    def load_json(self, zipfile: ZipFile, filename: str) -> Any:
        """Account for JSON values before allocating Python objects."""
        limit = self.get_limit(
            "PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE", self.MAX_JSON_OBJECT_SIZE
        )
        size = self.json_object_size
        quoted = escaped = False
        with zipfile.open(filename) as handle:
            prefix = handle.read(4)
            decoder = codecs.getincrementaldecoder(json.detect_encoding(prefix))()
            chunk = prefix
            while chunk:
                # json.load keeps decoded source and parsed objects at once.
                # Charge strings, containers and object members separately;
                # ignore punctuation inside strings, including across chunks.
                size += 2 * len(chunk)
                for character in decoder.decode(chunk):
                    if quoted:
                        if escaped:
                            escaped = False
                        elif character == "\\":
                            escaped = True
                        elif character == '"':
                            quoted = False
                    elif character == '"':
                        quoted = True
                        size += self.JSON_VALUE_OVERHEAD
                    elif character == "{":
                        size += self.JSON_OBJECT_OVERHEAD
                    elif character in "[,:":
                        size += self.JSON_VALUE_OVERHEAD
                if size > limit:
                    raise ZipSafetyError(
                        gettext("The project backup JSON exceeds the memory limit.")
                    )
                chunk = handle.read(1024 * 1024)
            decoder.decode(b"", final=True)
        self.json_object_size = size
        with zipfile.open(filename) as handle:
            return json.load(handle)

    def load_data(self, zipfile: ZipFile) -> None:
        self.data = self.load_json(zipfile, "weblate-backup.json")
        self.validate_data()
        self.timestamp = datetime.fromisoformat(self.data["metadata"]["timestamp"])

    def load_memory(self, zipfile: ZipFile) -> list[dict[str, Any]]:
        if self.memory_loaded:
            return self.memory_data
        data = self.load_json(zipfile, "weblate-memory.json")
        validate_schema(data, "weblate-memory.schema.json")
        self.validate_memory_objects(data)
        self.memory_data = data
        self.memory_loaded = True
        return data

    # ruff: ignore[complex-structure, too-many-branches, too-many-statements, too-many-locals]
    def validate_component_object(
        self,
        zipfile: ZipFile,
        filename: str,
        data: dict[str, Any],
    ) -> None:
        component = data["component"]
        path = filename
        backend = VCS_REGISTRY.get(component["vcs"])
        if backend is not None and backend.component_clear_fields:
            settings_component = Component(vcs=component["vcs"], repo=component["repo"])
            if not settings_component.is_repo_link:
                for field in settings_component.clear_inapplicable_repository_fields():
                    component[field] = getattr(settings_component, field)
        for field in ("local_revision", "remote_revision"):
            revision = component[field]
            if revision and not is_valid_revision_hash(revision):
                raise ValidationError(
                    {
                        f"{path}.component.{field}": [
                            gettext(
                                "Revision must be a complete hexadecimal object ID."
                            )
                        ]
                    }
                )
        # Keep the established top-level error keys for repository URLs while
        # still using the validators declared on the Component model fields.
        self.validate_model_data(
            Component,
            {"repo": component["repo"], "push": component["push"]},
            "",
        )
        component_object = self.validate_model_data(
            Component,
            component,
            f"{path}.component",
            exclude=frozenset(
                {
                    "category",
                    "push",
                    "repo",
                    "secondary_language",
                    "source_language",
                }
            ),
            overrides={
                "project": self.validation_project,
                "push": component["push"],
                "repo": component["repo"],
            },
        )
        for field in ("repo", "push"):
            url = getattr(component_object, field)
            # Repository links are resolved on restore, not passed to the VCS
            if not url or (field == "repo" and component_object.is_repo_link):
                continue
            try:
                component_object.repository_class.validate_remote_url(url)
            except RepositoryError as error:
                raise ValidationError(
                    {
                        field: gettext("Could not validate repository URL: %s")
                        % component_object.error_text(error)
                    }
                ) from error
        source_language = self.validate_language(
            component["source_language"], f"{path}.component.source_language"
        )
        component_object.source_language = source_language
        if secondary := component.get("secondary_language"):
            component_object.secondary_language = self.validate_language(
                secondary, f"{path}.component.secondary_language"
            )
        try:
            component_object.clean_model_settings()
            component_object.clean_branches()
        except ValidationError as error:
            raise self.contextualize_validation_error(
                error, f"{path}.component"
            ) from error
        enforced_checks: set[str] = set()
        for index, name in enumerate(component["enforced_checks"]):
            self.validate_model_data(
                Check,
                {"name": name, "dismissed": False},
                f"{path}.component.enforced_checks[{index}]",
            )
            if name in enforced_checks:
                raise ValidationError(
                    {
                        f"{path}.component.enforced_checks[{index}]": [
                            gettext("Duplicate check name.")
                        ]
                    }
                )
            enforced_checks.add(name)

        category = component.get("category", "")
        if category and category not in self.category_paths:
            raise ValidationError(
                {
                    f"{path}.component.category": [
                        gettext("Referenced category does not exist.")
                    ]
                }
            )
        sibling = (category, component["slug"])
        if sibling in self.path_siblings:
            raise ValidationError(
                {
                    f"{path}.component.slug": [
                        gettext("Duplicate category or component slug.")
                    ]
                }
            )
        self.path_siblings.add(sibling)
        folded_sibling = (category, component["slug"].upper())
        if folded_sibling in self.component_slug_siblings:
            raise ValidationError(
                {f"{path}.component.slug": [gettext("Duplicate component slug.")]}
            )
        self.component_slug_siblings.add(folded_sibling)
        name_sibling = (category, component["name"])
        if name_sibling in self.name_siblings:
            raise ValidationError(
                {
                    f"{path}.component.name": [
                        gettext("Duplicate category or component name.")
                    ]
                }
            )
        self.name_siblings.add(name_sibling)
        full_slug = f"{category}/{component['slug']}" if category else component["slug"]
        expected_filename = f"{self.COMPONENTS_PREFIX}{full_slug}.json"
        if filename != expected_filename:
            raise ValidationError(
                {
                    filename: [
                        gettext(
                            "Component filename does not match its category and slug."
                        )
                    ]
                }
            )
        if full_slug in self.component_full_slugs:
            raise ValidationError({filename: [gettext("Duplicate component slug.")]})
        self.component_full_slugs.add(full_slug)
        self.component_vcs[full_slug] = VCS_REGISTRY.get_unfiltered_data().get(
            component["vcs"]
        )
        if component["repo"].startswith("weblate:"):
            self.component_repo_links.add(full_slug)

        translation_ids: set[int] = set()
        resolved_languages: dict[int, Language] = {}
        language_sources: dict[str, list[dict]] = defaultdict(list)
        source_translation_ids: list[int] = []
        for index, item in enumerate(data["translations"]):
            item_path = f"{path}.translations[{index}]"
            if TRANSLATION_REVISION_RE.fullmatch(item["revision"]) is None:
                raise ValidationError(
                    {
                        f"{item_path}.revision": [
                            gettext("Translation revision has an invalid format.")
                        ]
                    }
                )
            self.validate_model_data(
                Translation,
                item,
                item_path,
                exclude=frozenset({"id", "plural"}),
                allow_blank=frozenset({"filename"}),
            )
            if item["filename"]:
                try:
                    validate_filename(item["filename"])
                except ValidationError as error:
                    raise ValidationError(
                        {f"{item_path}.filename": error.messages}
                    ) from error
            self.validate_model_data(
                Plural, item["plural"], f"{item_path}.plural", model_clean=True
            )
            language = self.validate_language(
                item["language_code"], f"{item_path}.language_code", file_code=True
            )
            if item["id"] in translation_ids:
                raise ValidationError(
                    {f"{item_path}.id": [gettext("Duplicate translation identifier.")]}
                )
            translation_ids.add(item["id"])
            resolved_languages[item["id"]] = language
            language_sources[language.code].append(item)
            if language.code == source_language.code:
                source_translation_ids.append(item["id"])
        if len(source_translation_ids) > 1:
            # Collect conflicts in subsequent components before rejecting the
            # archive. Unit references cannot be validated without a unique source.
            self.record_language_collisions(
                component_object, filename, language_sources, data
            )
            return
        if len(source_translation_ids) != 1:
            raise ValidationError(
                {
                    f"{path}.translations": [
                        gettext(
                            "Component has to contain exactly one source translation."
                        )
                    ]
                }
            )
        source_translation_id = source_translation_ids[0]

        unit_hashes_by_translation: dict[int, set[str]] = defaultdict(set)
        for index, item in enumerate(data["units"]):
            item_path = f"{path}.units[{index}]"
            self.validate_model_data(
                Unit,
                item,
                item_path,
                # File imports can store empty sources, including keyed strings.
                allow_blank=frozenset({"details", "source"}),
                exclude=frozenset(
                    {
                        "checks",
                        "comments",
                        "id_hash",
                        "labels",
                        "pending",
                        "suggestions",
                        "translation_id",
                    }
                ),
            )
            self.validate_checksum(item["id_hash"], f"{item_path}.id_hash")
            translation_id = item["translation_id"]
            if translation_id not in translation_ids:
                raise ValidationError(
                    {
                        f"{item_path}.translation_id": [
                            gettext("Referenced translation does not exist.")
                        ]
                    }
                )
            if item["id_hash"] in unit_hashes_by_translation[translation_id]:
                raise ValidationError(
                    {f"{item_path}.id_hash": [gettext("Duplicate unit checksum.")]}
                )
            unit_hashes_by_translation[translation_id].add(item["id_hash"])
            for label_index, label in enumerate(item["labels"]):
                if label not in self.label_names:
                    raise ValidationError(
                        {
                            f"{item_path}.labels[{label_index}]": [
                                gettext("Referenced label does not exist.")
                            ]
                        }
                    )
            for comment_index, comment in enumerate(item["comments"]):
                self.validate_model_data(
                    Comment,
                    comment,
                    f"{item_path}.comments[{comment_index}]",
                    exclude=frozenset({"user"}),
                )
            for suggestion_index, suggestion in enumerate(item["suggestions"]):
                suggestion_path = f"{item_path}.suggestions[{suggestion_index}]"
                self.validate_model_data(
                    Suggestion,
                    suggestion,
                    suggestion_path,
                    exclude=frozenset({"user", "votes"}),
                )
                for vote_index, vote in enumerate(suggestion["votes"]):
                    self.validate_model_data(
                        Vote,
                        vote,
                        f"{suggestion_path}.votes[{vote_index}]",
                        exclude=frozenset({"user"}),
                    )
            check_names: set[str] = set()
            for check_index, check in enumerate(item["checks"]):
                self.validate_model_data(
                    Check, check, f"{item_path}.checks[{check_index}]"
                )
                if check["name"] in check_names:
                    raise ValidationError(
                        {
                            f"{item_path}.checks[{check_index}].name": [
                                gettext("Duplicate check name.")
                            ]
                        }
                    )
                check_names.add(check["name"])

        source_hashes = unit_hashes_by_translation[source_translation_id]
        for translation_id, hashes in unit_hashes_by_translation.items():
            if translation_id == source_translation_id:
                continue
            missing = hashes - source_hashes
            if missing:
                raise ValidationError(
                    {
                        f"{path}.units": [
                            gettext(
                                "A translated unit references a missing source unit."
                            )
                        ]
                    }
                )

        for index, item in enumerate(data.get("pending_unit_changes", [])):
            item_path = f"{path}.pending_unit_changes[{index}]"
            self.validate_model_data(
                PendingUnitChange,
                item,
                item_path,
                exclude=frozenset({"author", "translation_id", "unit_id_hash"}),
            )
            self.validate_checksum(item["unit_id_hash"], f"{item_path}.unit_id_hash")
            translation_id = item["translation_id"]
            if translation_id not in translation_ids:
                raise ValidationError(
                    {
                        f"{item_path}.translation_id": [
                            gettext("Referenced translation does not exist.")
                        ]
                    }
                )
            if item["unit_id_hash"] not in unit_hashes_by_translation[translation_id]:
                raise ValidationError(
                    {
                        f"{item_path}.unit_id_hash": [
                            gettext("Referenced unit does not exist.")
                        ]
                    }
                )

        for index, item in enumerate(data["screenshots"]):
            item_path = f"{path}.screenshots[{index}]"
            self.validate_model_data(
                Screenshot,
                item,
                item_path,
                exclude=frozenset({"image", "translation_id", "units", "user"}),
            )
            translation_id = item["translation_id"]
            if translation_id not in translation_ids:
                raise ValidationError(
                    {
                        f"{item_path}.translation_id": [
                            gettext("Referenced translation does not exist.")
                        ]
                    }
                )
            image = item["image"]
            if (
                image != os.path.basename(image)
                or "/" in image
                or "\\" in image
                or not image
            ):
                raise ValidationError(
                    {f"{item_path}.image": [gettext("Screenshot filename is invalid.")]}
                )
            member_name = f"screenshots/{image}"
            try:
                info = zipfile.getinfo(member_name)
            except KeyError as error:
                raise ValidationError(
                    {
                        f"{item_path}.image": [
                            gettext("Referenced screenshot image does not exist.")
                        ]
                    }
                ) from error
            if info.file_size > settings.ALLOWED_ASSET_SIZE:
                raise ValidationError(
                    {f"{item_path}.image": [gettext("Uploaded file is too big.")]}
                )
            with zipfile.open(info) as handle:
                content = handle.read(settings.ALLOWED_ASSET_SIZE + 1)
            if len(content) > settings.ALLOWED_ASSET_SIZE:
                raise ValidationError(
                    {f"{item_path}.image": [gettext("Uploaded file is too big.")]}
                )
            restored_image = File(BytesIO(content), name=image)
            try:
                restored_image.name = normalize_screenshot_filename(restored_image)
                Screenshot.validate_image_file(restored_image)
            except ValidationError as error:
                raise ValidationError(
                    {
                        f"{item_path}.image": [
                            gettext("Could not validate screenshot: %(error)s")
                            % {"error": error}
                        ]
                    }
                ) from error
            for unit_index, checksum in enumerate(item["units"]):
                self.validate_checksum(checksum, f"{item_path}.units[{unit_index}]")
                if checksum not in unit_hashes_by_translation[translation_id]:
                    raise ValidationError(
                        {
                            f"{item_path}.units[{unit_index}]": [
                                gettext("Referenced unit does not exist.")
                            ]
                        }
                    )

        self.record_language_collisions(
            component_object, filename, language_sources, data
        )
        skipped = self.duplicate_targets.get(filename, {})
        for index, item in enumerate(data["translations"]):
            if item["id"] in skipped:
                continue
            plural = item["plural"]
            if plural["source"] in {
                Plural.SOURCE_CLDR,
                Plural.SOURCE_ANDROID,
                Plural.SOURCE_QT,
            }:
                language = resolved_languages[item["id"]]
                self.find_managed_plural(
                    language,
                    plural,
                    f"{filename}.translations[{index}] ({item['filename']})",
                )

    def record_language_collisions(
        self,
        component: Component,
        filename: str,
        groups: dict[str, list[dict]],
        data: dict,
    ) -> None:
        duplicates = {code: rows for code, rows in groups.items() if len(rows) > 1}
        if not duplicates:
            return
        counts: dict[int, Counter[str]] = defaultdict(Counter)
        for unit in data["units"]:
            count = counts[unit["translation_id"]]
            count["units"] += 1
            count["comments"] += len(unit["comments"])
            count["suggestions"] += len(unit["suggestions"])
            count["votes"] += sum(
                len(suggestion["votes"]) for suggestion in unit["suggestions"]
            )
            count["checks"] += len(unit["checks"])
            if "pending_unit_changes" not in data and unit.get("pending"):
                count["pending_unit_changes"] += 1
        for key in ("pending_unit_changes", "screenshots"):
            for item in data.get(key, []):
                counts[item["translation_id"]][key] += 1
        skipped: dict[int, SkippedTranslation] = {}
        self.duplicate_targets[filename] = skipped
        component_slug = self.get_component_backup_slug(data["component"])
        for language, rows in duplicates.items():
            # Target paths in a full file mask scan are sorted lexicographically.
            ordered = sorted(rows, key=itemgetter("filename"))
            paths = {item["filename"] for item in rows}
            if language == component.source_language.code:
                problem = gettext(
                    "Multiple files resolve to the source language %(language)s."
                )
            elif (
                len(paths) != len(rows)
                or "" in paths
                or any(
                    component.get_lang_code(item["filename"]) != item["language_code"]
                    for item in rows
                )
            ):
                problem = gettext(
                    "Cannot determine which file the component will scan first for %(language)s."
                )
            else:
                problem = ""
            if problem:
                files = ", ".join(
                    f"{row['language_code']} ({row['filename']})" for row in ordered
                )
                self.duplicate_errors.append(
                    f"{component_slug}: {problem % {'language': language}} {files}"
                )
                continue
            keep = ordered[0]
            for item in ordered[1:]:
                count = counts[item["id"]]
                skipped[item["id"]] = SkippedTranslation(
                    component=component_slug,
                    language=language,
                    code=item["language_code"],
                    filename=item["filename"],
                    kept_code=keep["language_code"],
                    kept_filename=keep["filename"],
                    units=count["units"],
                    comments=count["comments"],
                    suggestions=count["suggestions"],
                    checks=count["checks"],
                    votes=count["votes"],
                    pending=count["pending_unit_changes"],
                    screenshots=count["screenshots"],
                )

    @property
    def skipped_translations(self) -> list[SkippedTranslation]:
        return [
            item
            for targets in self.duplicate_targets.values()
            for item in targets.values()
        ]

    @property
    def duplicate_scope(self) -> str:
        """Bind approval to the exact omissions displayed in the preview."""
        if not self.duplicate_targets:
            return ""
        records = sorted(
            self.skipped_translations, key=itemgetter("component", "filename")
        )
        return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()

    def duplicate_warnings(self) -> list[str]:
        return [
            gettext(
                "%(component)s: %(kept_code)s (%(kept_filename)s) and %(code)s (%(filename)s) "
                "resolve to %(language)s. Keeping %(kept_filename)s omits %(filename)s from Weblate "
                "(units: %(units)d, comments: %(comments)d, suggestions: %(suggestions)d, "
                "votes: %(votes)d, checks: %(checks)d, pending edits: %(pending)d, screenshots: %(screenshots)d)."
            )
            % item
            for item in self.skipped_translations
        ]

    def validate_team_references(self, *, validate_roles: bool) -> None:
        if validate_roles:
            roles = {role.name for role in Role.objects.all()}
            assignable_roles = {
                role.name for role in Role.objects.assignable_to_project_team()
            }
        else:
            roles = assignable_roles = set()
        for index, team in enumerate(self.data.get("teams", [])):
            path = f"teams[{index}]"
            for component_index, component in enumerate(team["components"]):
                if component not in self.component_full_slugs:
                    raise ValidationError(
                        {
                            f"{path}.components[{component_index}]": [
                                gettext("Referenced component does not exist.")
                            ]
                        }
                    )
            if validate_roles:
                for role_index, role in enumerate(team["roles"]):
                    if role not in roles:
                        raise ValidationError(
                            {
                                f"{path}.roles[{role_index}]": [
                                    gettext("Referenced role does not exist.")
                                ]
                            }
                        )
                    if role not in assignable_roles:
                        raise ValidationError(
                            {
                                f"{path}.roles[{role_index}]": [
                                    gettext(
                                        "Referenced role cannot be assigned to a project team."
                                    )
                                ]
                            }
                        )

    def validate_vcs_component_paths(self, zipfile: ZipFile) -> None:
        """Ensure every restored repository member belongs to a local component."""
        for info in zipfile.infolist():
            if info.is_dir() or not info.filename.startswith(self.VCS_PREFIX):
                continue
            path = info.filename[self.VCS_PREFIX_LEN :]
            component = self.get_vcs_component(path)
            if component is None:
                raise ValidationError(
                    {
                        info.filename: [
                            gettext(
                                "Repository data does not belong to a restored component."
                            )
                        ]
                    }
                )
            if component in self.component_repo_links:
                raise ValidationError(
                    {
                        info.filename: [
                            gettext(
                                "Repository-linked components can not contain repository data."
                            )
                        ]
                    }
                )

    @overload
    def load_component(
        self,
        zipfile: ZipFile,
        filename: str,
        *,
        skip_linked: bool = False,
        do_restore: Literal[False] = False,
        actor: None = None,
        changes: None = None,
    ) -> bool: ...

    @overload
    def load_component(
        self,
        zipfile: ZipFile,
        filename: str,
        *,
        skip_linked: bool = False,
        do_restore: Literal[True],
        actor: User,
        changes: list[Change],
    ) -> bool: ...

    def load_component(
        self,
        zipfile: ZipFile,
        filename: str,
        *,
        skip_linked: bool = False,
        do_restore: bool = False,
        actor: User | None = None,
        changes: list[Change] | None = None,
    ) -> bool:
        try:
            data = self.component_data[filename]
        except KeyError:
            data = self.load_json(zipfile, filename)
            validate_schema(data, "weblate-component.schema.json")
            self.prepare_component_parameters(data["component"], filename)
            self.validate_component_object(zipfile, filename, data)
            self.component_data[filename] = data
        if skip_linked and data["component"]["repo"].startswith("weblate:"):
            return False
        if do_restore:
            if actor is None:
                msg = "Need a restore actor."
                raise TypeError(msg)
            if changes is None:
                msg = "Need a restore changes list."
                raise TypeError(msg)
            if skipped := self.duplicate_targets.get(filename):
                aliases = {item["code"]: item["kept_code"] for item in skipped.values()}
                for proposal in data.get("glossary_term_proposals", []):
                    code = proposal["translation_language"]
                    if code in aliases:
                        proposal["translation_language"] = aliases[code]
                data["translations"] = [
                    item for item in data["translations"] if item["id"] not in skipped
                ]
                for key in ("units", "pending_unit_changes", "screenshots"):
                    if key in data:
                        data[key] = [
                            item
                            for item in data[key]
                            if item["translation_id"] not in skipped
                        ]
            return self.restore_component(zipfile, data, actor, changes)
        return True

    @overload
    def load_components(
        self,
        zipfile: ZipFile,
        *,
        do_restore: Literal[False] = False,
        actor: None = None,
        changes: None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None: ...

    @overload
    def load_components(
        self,
        zipfile: ZipFile,
        *,
        do_restore: Literal[True],
        actor: User,
        changes: list[Change],
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None: ...

    def load_components(
        self,
        zipfile: ZipFile,
        *,
        do_restore: bool = False,
        actor: User | None = None,
        changes: list[Change] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        pending: list[str] = []
        if do_restore:
            if actor is None:
                msg = "Need a restore actor."
                raise TypeError(msg)
            if changes is None:
                msg = "Need a restore changes list."
                raise TypeError(msg)
            restored = 0
            components = self.list_components(zipfile)
            total = len(components)
            for component in components:
                processed = self.load_component(
                    zipfile,
                    component,
                    skip_linked=True,
                    do_restore=True,
                    actor=actor,
                    changes=changes,
                )
                if not processed:
                    pending.append(component)
                else:
                    restored += 1
                    if progress_callback is not None:
                        progress_callback(restored, total)
            for component in pending:
                self.load_component(
                    zipfile,
                    component,
                    skip_linked=False,
                    do_restore=True,
                    actor=actor,
                    changes=changes,
                )
                restored += 1
                if progress_callback is not None:
                    progress_callback(restored, total)
            return

        for component in self.list_components(zipfile):
            processed = self.load_component(
                zipfile,
                component,
                skip_linked=True,
                do_restore=False,
            )
            if not processed:
                pending.append(component)
        for component in pending:
            self.load_component(
                zipfile,
                component,
                skip_linked=False,
                do_restore=False,
            )

    def validate(self, *, preview: bool = False) -> None:
        input_file = self.filename or self.fileio
        if input_file is None:
            msg = "Can not validate None file."
            raise TypeError(msg)
        self.validated = False
        with ZipFile(input_file, "r") as zipfile:
            self.validate_archive(zipfile)
            if self.duplicate_targets and not preview:
                raise ValidationError(
                    [
                        gettext(
                            "Multiple backup languages resolve to one destination language. Check SIMPLIFY_LANGUAGES."
                        ),
                        *self.duplicate_warnings(),
                    ]
                )
        self.validated = True

    def validate_archive(
        self,
        zipfile: ZipFile,
        *,
        target_project_name: str | None = None,
        target_project_slug: str | None = None,
        validate_roles: bool = False,
    ) -> None:
        """Validate and cache all restore input before any state is changed."""
        self.duplicate_errors.clear()
        self.duplicate_targets.clear()
        self.component_data.clear()
        self.skipped_parameters.clear()
        self.memory_data.clear()
        self.memory_loaded = False
        self.json_object_size = 0
        self.component_full_slugs = set()
        self.component_slug_siblings = set()
        self.component_slugs_by_length = []
        self.component_repo_links = set()
        self.component_vcs = {}
        self.category_paths = set()
        self.path_siblings = set()
        self.name_siblings = set()
        self.label_names = set()
        self.validation_project = None
        self.validation_languages_cache = None
        self.validated_languages.clear()
        self.validate_zip_members(zipfile)
        self.load_data(zipfile)
        self.validate_project_objects(
            target_project_name=target_project_name,
            target_project_slug=target_project_slug,
        )
        self.load_memory(zipfile)
        self.load_components(zipfile)
        if self.duplicate_errors:
            raise ValidationError(
                [
                    gettext(
                        "Check the destination language definitions and SIMPLIFY_LANGUAGES."
                    ),
                    *self.duplicate_errors,
                    *self.duplicate_warnings(),
                ]
            )
        self.component_slugs_by_length = sorted(
            self.component_full_slugs, key=len, reverse=True
        )
        self.validate_vcs_component_paths(zipfile)
        self.validate_team_references(validate_roles=validate_roles)

    def restore_unit(
        self,
        item: dict,
        translation_lookup: dict[int, Translation],
        source_unit_lookup: dict[int, int] | None = None,
    ) -> Unit:
        kwargs = item.copy()
        for skip in ("labels", "comments", "suggestions", "checks", "pending"):
            kwargs.pop(skip, None)
        kwargs["id_hash"] = checksum_to_hash(kwargs["id_hash"])
        kwargs["translation_id"] = translation_lookup[kwargs["translation_id"]].id
        if source_unit_lookup is not None:
            kwargs["source_unit_id"] = source_unit_lookup[item["id_hash"]]
        unit = Unit(**kwargs)
        unit.import_data = item
        return unit

    def lookup_backup_user(self, username: str | None) -> User:
        if not username:
            return get_anonymous()
        if username not in self.user_cache:
            self.user_cache[username] = (
                User.objects.filter(username=username).first() or get_anonymous()
            )
        user = self.user_cache[username]
        if user.is_anonymous and username != settings.ANONYMOUS_USER_NAME:
            self.unmapped_usernames.add(username)
        return user

    @cached_property
    def bot_names(self) -> dict[str, str]:
        return internal_bot_names()

    def restore_user(self, username: str | None) -> User:
        if self.restore_actor is None:
            msg = "Need a restore actor."
            raise TypeError(msg)
        if not username:
            return get_anonymous()
        if username in self.bot_names:
            if username not in self.user_cache:
                scope, name = username.split(":", 1)
                self.user_cache[username] = User.objects.get_or_create_bot(
                    scope=scope, name=name, verbose=self.bot_names[username]
                )
            user = self.user_cache[username]
            if (
                user.username == username
                and user.is_bot
                and not user.is_active
                and not user.has_usable_password()
            ):
                return user
            self.conflicting_bot_names.add(username)
            return get_anonymous()
        user = self.lookup_backup_user(username)
        if (
            self.restore_actor.is_superuser
            or user == self.restore_actor
            or user.is_anonymous
        ):
            return user
        try:
            validate_team_assignable_user(user)
        except ValidationError:
            self.unmapped_usernames.add(username)
            return get_anonymous()
        if self.project is None:
            msg = "Need a restored project."
            raise TypeError(msg)
        if username not in self.author_claims:
            claim = self.author_claims_by_user.get(user.pk)
            if claim is None:
                claim = BackupAuthorClaim.objects.create(
                    project=self.project, user=user
                )
                self.author_claims_by_user[user.pk] = claim
            self.author_claims[username] = claim
        self.pending_usernames.add(user.username)
        return get_anonymous()

    def restore_with_user(
        self, data: dict[str, Any], field: str = "user", remove: str | None = None
    ) -> dict[str, Any]:
        data = data.copy()
        data.pop("backup_author_claim", None)
        data.pop("backup_author_claim_id", None)
        if remove is not None:
            data.pop(remove)
        username = data[field]
        data[field] = self.restore_user(username)
        if claim := self.author_claims.get(username):
            data["backup_author_claim"] = claim
        return data

    def invite_backup_user(
        self, user: User, group: Group, languages: list[Language], *, team_admin: bool
    ) -> Invitation:
        if self.restore_actor is None:
            msg = "Need a restore actor."
            raise TypeError(msg)
        claim = self.author_claims_by_user.get(user.pk)
        if claim is not None and claim.invitation_id is not None:
            claim = None
        invitation = create_team_invitation(
            author=self.restore_actor,
            group=group,
            project=self.project,
            user=user,
            limit_languages=languages,
            team_admin=team_admin,
            backup_author_claim=claim,
            defer_email=True,
        )
        self.pending_usernames.add(user.username)
        return invitation

    def exclude_limited_admins(
        self, records: dict[str, str | dict[str, Any]], admin_names: set[str]
    ) -> None:
        for username, member in records.items():
            if (
                username in admin_names
                and isinstance(member, dict)
                and member.get("limit_languages")
            ):
                admin_names.remove(username)
                self.omitted_limited_admins = True

    @transaction.atomic
    def restore_team_members(
        self,
        group: Group,
        members: Sequence[str | dict[str, Any]],
        *,
        admins: list[str] | None = None,
    ) -> None:
        if self.restore_actor is None:
            msg = "Need a restore actor."
            raise TypeError(msg)
        with (
            acting_user_context(self.restore_actor),
            audit_team_changes(group, self.restore_actor),
        ):
            admins = admins or []
            records: dict[str, str | dict[str, Any]] = {}
            for member in members:
                username = member if isinstance(member, str) else member["username"]
                if username in self.bot_names:
                    continue
                user = self.lookup_backup_user(username)
                if user.is_anonymous or user.username in self.bot_names:
                    continue
                username = user.username
                self.user_cache[username] = user
                previous = records.get(username)
                previous_languages = (
                    []
                    if isinstance(previous, str) or previous is None
                    else previous.get("limit_languages", [])
                )
                languages = (
                    [] if isinstance(member, str) else member.get("limit_languages", [])
                )
                if previous is not None and set(previous_languages) != set(languages):
                    warnings.warn(
                        f"Conflicting language limits for {username!r} in backup.",
                        stacklevel=2,
                    )
                records[username] = member
            admin_names = set()
            for username in admins:
                if username in self.bot_names:
                    continue
                user = self.lookup_backup_user(username)
                if not user.is_anonymous and user.username not in self.bot_names:
                    self.user_cache[user.username] = user
                    admin_names.add(user.username)
                    records.setdefault(user.username, user.username)
            self.exclude_limited_admins(records, admin_names)
            desired: set[int] = set()
            desired_admins: list[User] = []
            for username, member in records.items():
                languages = (
                    [] if isinstance(member, str) else member.get("limit_languages", [])
                )
                user = self.lookup_backup_user(username)
                if user.is_anonymous:
                    continue
                if not self.restore_actor.is_superuser and user != self.restore_actor:
                    try:
                        validate_team_assignable_user(user)
                    except ValidationError:
                        self.unmapped_usernames.add(username)
                        continue
                    limit_languages = [
                        self.import_language(code) for code in dict.fromkeys(languages)
                    ]
                    self.invite_backup_user(
                        user, group, limit_languages, team_admin=username in admin_names
                    )
                    continue
                desired.add(user.pk)
                limit_languages = [
                    self.import_language(code) for code in dict.fromkeys(languages)
                ]
                user.add_team(None, group, user=self.restore_actor)
                TeamMembership.objects.get(user=user, group=group).set_limit_languages(
                    limit_languages, actor=self.restore_actor
                )
                if username in admin_names:
                    desired_admins.append(user)
            if (
                not self.restore_actor.is_superuser
                and group.user_set.filter(pk=self.restore_actor.pk).exists()
            ):
                desired.add(self.restore_actor.pk)
            for user in group.user_set.exclude(pk__in=desired):
                user.remove_team(None, group)
            group.admins.set(desired_admins)

    @staticmethod
    def get_items_from_cache(cache: dict[str, Any], keys: list[str]) -> list:
        return [value for key in keys if (value := cache.get(key))]

    def restore_team(self, team: dict, group: Group | None = None) -> None:
        if self.restore_actor is None:
            msg = "Need a restore actor."
            raise TypeError(msg)
        if group is None:
            group = Group(
                name=team["name"],
                defining_project=self.project,
                internal=team.get("internal", False),
            )
        with (
            acting_user_context(self.restore_actor),
            audit_team_changes(group, self.restore_actor),
        ):
            self.restore_team_definition(team, group)

    def restore_team_definition(self, team: dict[str, Any], group: Group) -> None:
        if group.pk is None:
            group.save()
            group.projects.add(self.project)

        group.language_selection = team["language_selection"]
        group.enforced_2fa = team["enforced_2fa"]
        group.save(update_fields=["language_selection", "enforced_2fa"])

        group.roles.set(self.get_items_from_cache(self.roles_cache, team["roles"]))
        group.components.set(
            self.get_items_from_cache(self.components_cache, team["components"])
        )
        group.languages.set(self.import_language(code) for code in team["languages"])
        self.restore_team_members(group, team["members"], admins=team["admins"])

        autogroups = [
            AutoGroup(match=match, group=group) for match in team["autogroups"]
        ]
        AutoGroup.objects.bulk_create(autogroups)

    def restore_teams(self, data: list[dict]) -> None:
        self.roles_cache = {
            role.name: role for role in Role.objects.assignable_to_project_team()
        }
        self.create_language_cache()
        if self.project is None:
            raise TypeError
        generated_teams = {
            group.name: group
            for group in self.project.defined_groups.filter(internal=True)
        }
        teams_by_name: dict[str, list[int]] = defaultdict(list)
        for index, team in enumerate(data):
            teams_by_name[team["name"]].append(index)
        builtin_entries: set[int] = set()
        for name, indexes in teams_by_name.items():
            explicit = [
                index for index in indexes if data[index].get("internal") is True
            ]
            if explicit:
                builtin_entries.add(explicit[0])
                continue
            if (
                name in generated_teams
                and len(indexes) == 1
                and "internal" not in data[indexes[0]]
            ):
                builtin_entries.add(indexes[0])
            # Older duplicates have no team type, and roles can be customized.
            # Keep every ambiguous entry editable rather than guess its type.
        # Reserve built-in names even when a preceding custom entry has the
        # same name and current settings did not generate the built-in team.
        used_names = set(self.project.defined_groups.values_list("name", flat=True)) | {
            data[index]["name"] for index in builtin_entries
        }
        # ruff: ignore[private-member-access]
        allocator = TeamNameAllocator(
            used_names | {team["name"] for team in data},
            cast("int", Group._meta.get_field("name").max_length),
        )
        for index, team in enumerate(data):
            name = team["name"]
            if team["components"] and not self.get_items_from_cache(
                self.components_cache, team["components"]
            ):
                # Without component assignments, the team applies project-wide.
                self.skipped_teams.append(name)
                continue
            is_builtin = index in builtin_entries
            group = generated_teams.pop(name, None) if is_builtin else None
            if not is_builtin and name in used_names:
                new_name = allocator.allocate(name)
                self.renamed_teams.append((name, new_name))
                team = {**team, "name": new_name, "internal": False}
            used_names.add(team["name"])
            self.restore_team(team, group)

    def finish_author_invitations(self) -> None:
        if self.project is None or self.restore_actor is None:
            msg = "Need a restored project and actor."
            raise TypeError(msg)
        pending = [
            claim
            for claim in self.author_claims_by_user.values()
            if claim.invitation_id is None
        ]
        if not pending:
            return
        names = set(self.project.defined_groups.values_list("name", flat=True))
        base_name = gettext("Imported authors")
        name = base_name
        suffix = 1
        while name in names:
            suffix += 1
            name = f"{base_name} ({suffix})"
        group = Group(name=name, defining_project=self.project)
        with audit_team_changes(group, self.restore_actor):
            group.save()
            group.projects.add(self.project)
        for claim in pending:
            self.invite_backup_user(claim.user, group, [], team_admin=False)

    def get_restricted_components(self) -> list[str]:
        """List restricted component paths in the validated backup for preview."""
        return sorted(
            self.get_component_backup_slug(data["component"])
            for data in self.component_data.values()
            if data["component"]["restricted"]
        )

    def get_restore_warnings(self) -> list[str]:
        """Return user-facing warnings for all changes made during import."""
        project_warnings = []
        if self.omitted_limited_admins:
            project_warnings.append(
                gettext(
                    "Team administrator grants were skipped for members with language limits."
                )
            )
        if (
            self.public_only_restore
            and self.project is not None
            and self.project.access_control == Project.ACCESS_PUBLIC
            and (original_access := self.data["project"]["access_control"])
            != Project.ACCESS_PUBLIC
        ):
            project_warnings.append(
                gettext(
                    "Project access changed from %(original)s to %(current)s because the target workspace's billing plan requires public content."
                )
                % {
                    "original": dict(Project.ACCESS_CHOICES)[original_access],
                    "current": self.project.get_access_control_display(),
                }
            )
        return (
            project_warnings
            + [
                gettext(
                    "Component %(component)s was skipped because its linked repository is unavailable."
                )
                % {"component": component}
                for component in self.skipped_components
            ]
            + [
                gettext(
                    "Restricted component %(component)s was restored as public because the target workspace's billing plan requires public content."
                )
                % {"component": component}
                for component in self.components_made_public
            ]
            + [
                gettext(
                    "User %(username)s was skipped because no eligible local account matches the backup."
                )
                % {"username": username}
                for username in sorted(self.unmapped_usernames)
            ]
            + [
                gettext(
                    "User %(username)s is awaiting invitation acceptance; imported authorship remains anonymous until accepted."
                )
                % {"username": username}
                for username in sorted(self.pending_usernames)
            ]
            + [
                gettext(
                    "Authorship for %(username)s was skipped because the local account conflicts with the internal bot definition."
                )
                % {"username": name}
                for name in sorted(self.conflicting_bot_names)
            ]
            + self.duplicate_warnings()
            + get_team_rename_warnings(self.renamed_teams)
            + [
                gettext(
                    "Team %(team)s was skipped because none of its components were restored."
                )
                % {"team": team}
                for team in self.skipped_teams
            ]
            + [
                (
                    gettext(
                        "Parameter %(parameter)s in %(family)s of %(component)s was skipped because it is unknown."
                    )
                    if unknown
                    else gettext(
                        "Parameter %(parameter)s in %(family)s of %(component)s was skipped because it is not applicable."
                    )
                )
                % {
                    "parameter": key,
                    "family": (
                        gettext("Version control parameters")
                        if family == "vcs_params"
                        else gettext("File format parameters")
                    ),
                    "component": component,
                }
                for component, family, key, unknown in self.skipped_parameters
            ]
        )

    def restore_pending_unit_changes(
        self,
        data: dict,
        *,
        actor: User,
        units: list[Unit],
        pending_unit_change_map: dict[tuple[int, int], list[dict]] | None = None,
    ) -> None:
        if "pending_unit_changes" in data:
            pending_unit_changes: list[PendingUnitChange] = []
            if pending_unit_change_map is None:
                pending_unit_change_map = defaultdict(list)
                for item in data["pending_unit_changes"]:
                    pending_unit_change_map[
                        item["translation_id"], item["unit_id_hash"]
                    ].append(item)
            for unit in units:
                backup_unit = unit.import_data
                pending_unit_changes.extend(
                    (
                        PendingUnitChange(
                            unit=unit,
                            metadata={"actor_id": actor.pk},
                            **self.restore_with_user(
                                {"author": item["author"]}, field="author"
                            ),
                            target=item["target"],
                            explanation=item["explanation"],
                            source_unit_explanation=item["source_unit_explanation"],
                            timestamp=item["timestamp"],
                            add_unit=item["add_unit"],
                            state=item["state"],
                        )
                    )
                    for item in pending_unit_change_map.get(
                        (backup_unit["translation_id"], backup_unit["id_hash"]), []
                    )
                )
        else:
            pending_units = [unit for unit in units if unit.import_data.get("pending")]
            if not pending_units:
                return
            anonymous_id = get_anonymous().pk
            # django-stubs cannot track annotations returned by queryset helpers.
            authors = dict(
                Unit.objects.using(pending_units[0]._state.db or "default")  # type: ignore[misc]  # ruff: ignore[private-member-access]
                .filter(pk__in=[unit.pk for unit in pending_units])
                .with_last_content_author()
                .values_list("pk", "last_content_author_id")
            )
            pending_unit_changes = [
                PendingUnitChange(
                    unit=unit,
                    metadata={"actor_id": actor.pk},
                    author_id=authors[unit.pk] or anonymous_id,
                    target=unit.target,
                    explanation=unit.explanation,
                    source_unit_explanation=unit.source_unit.explanation,
                    state=unit.state,
                    add_unit=unit.details.get("add_unit", False),
                )
                for unit in pending_units
            ]

        if pending_unit_changes:
            PendingUnitChange.objects.bulk_create(
                pending_unit_changes, batch_size=self.IMPORT_BATCH_SIZE
            )

    @cached_property
    def legacy_source_labels(self) -> bool:
        version = self.data.get("metadata", {}).get("version")
        try:
            return not version or Version(version).release[:2] < (2027, 1)
        except InvalidVersion:
            return False

    def restore_unit_metadata(self, units: list[Unit]) -> None:
        for unit in units:
            item = unit.import_data
            legacy = (
                "Source needs review" in item["labels"] and self.legacy_source_labels
            )
            reported = legacy or any(
                comment.get("classification") == Comment.Classification.SOURCE_ISSUE
                and not comment["resolved"]
                for comment in item["comments"]
            )
            checked = any(check["name"] == "source_issue" for check in item["checks"])
            if not legacy and reported == checked:
                continue

            item = unit.import_data = item.copy()
            if legacy:
                item["labels"] = [
                    label for label in item["labels"] if label != "Source needs review"
                ]
                item["comments"] = [
                    *item["comments"],
                    {
                        "user": "weblate:update",
                        "timestamp": self.timestamp,
                        "comment": "Migrated from the ‘Source needs review’ label. Please review this string.",
                        "classification": Comment.Classification.SOURCE_ISSUE,
                        "resolved": False,
                    },
                ]
            if reported and not checked:
                item["checks"] = [
                    *item["checks"],
                    {"name": "source_issue", "dismissed": False},
                ]
            elif not reported:
                item["checks"] = [
                    check for check in item["checks"] if check["name"] != "source_issue"
                ]

        label_model = Unit.labels.through
        for label_batch in batched(
            (
                label_model(unit=unit, label=self.labels_map[label])
                for unit in units
                for label in unit.import_data["labels"]
            ),
            self.IMPORT_BATCH_SIZE,
        ):
            label_model.objects.bulk_create(label_batch)

        for comment_batch in batched(
            (
                Comment(unit=unit, **self.restore_with_user(comment))
                for unit in units
                for comment in unit.import_data["comments"]
            ),
            self.IMPORT_BATCH_SIZE,
        ):
            resolve_mentions(comment_batch)
            Comment.objects.bulk_create(comment_batch)

        for check_batch in batched(
            (
                Check(unit=unit, **check)
                for unit in units
                for check in unit.import_data["checks"]
            ),
            self.IMPORT_BATCH_SIZE,
        ):
            Check.objects.bulk_create(check_batch)

        for unit in units:
            # Suggestions
            if unit.import_data["suggestions"]:
                suggestions = Suggestion.objects.bulk_create(
                    Suggestion(
                        unit=unit, **self.restore_with_user(suggestion, remove="votes")
                    )
                    for suggestion in unit.import_data["suggestions"]
                )
                # Targets are not unique, so pair the created suggestions with
                # the backup data by position; bulk_create() preserves order.
                for suggestion, item in zip(
                    suggestions, unit.import_data["suggestions"], strict=True
                ):
                    if item["votes"]:
                        self.restore_votes(suggestion, item["votes"])

    def restore_votes(
        self, suggestion: Suggestion, votes: list[dict[str, Any]]
    ) -> None:
        ordinary = []
        claimed = []
        for vote in votes:
            values = self.restore_with_user(vote)
            claim = values.pop("backup_author_claim", None)
            if claim is None:
                ordinary.append(Vote(suggestion=suggestion, **values))
            else:
                claimed.append((claim, values["value"]))
        Vote.objects.bulk_create(ordinary, ignore_conflicts=True)
        if not claimed:
            return
        placeholder = None
        if not any(vote.user.is_anonymous for vote in ordinary):
            placeholder, _created = Vote.objects.get_or_create(
                suggestion=suggestion,
                user=get_anonymous(),
                defaults={"value": claimed[0][1]},
            )
        BackupAuthorVote.objects.bulk_create(
            BackupAuthorVote(
                claim=claim, suggestion=suggestion, value=value, placeholder=placeholder
            )
            for claim, value in claimed
        )

    def clear_unit_import_data(self, units: list[Unit]) -> None:
        for unit in units:
            unit.import_data = {}

    def get_pending_unit_change_map(
        self, data: dict
    ) -> dict[tuple[int, int], list[dict]] | None:
        if "pending_unit_changes" not in data:
            return None

        result: dict[tuple[int, int], list[dict]] = defaultdict(list)
        for item in data["pending_unit_changes"]:
            result[item["translation_id"], item["unit_id_hash"]].append(item)
        return result

    def restore_unit_batch(
        self,
        batch: list[Unit],
        data: dict,
        pending_unit_change_map: dict[tuple[int, int], list[dict]] | None,
        *,
        actor: User,
    ) -> list[Unit]:
        if not batch:
            return []

        units = Unit.objects.bulk_create(batch, batch_size=self.IMPORT_BATCH_SIZE)
        self.restore_unit_metadata(units)
        self.restore_pending_unit_changes(
            data,
            actor=actor,
            units=units,
            pending_unit_change_map=pending_unit_change_map,
        )
        self.clear_unit_import_data(units)
        return units

    def restore_source_unit_batch(
        self,
        batch: list[Unit],
        data: dict,
        pending_unit_change_map: dict[tuple[int, int], list[dict]] | None,
        source_unit_lookup: dict[int, int],
        *,
        actor: User,
    ) -> None:
        if not batch:
            return

        source_units = Unit.objects.bulk_create(
            batch, batch_size=self.IMPORT_BATCH_SIZE
        )
        for unit in source_units:
            unit.source_unit = unit
        Unit.objects.filter(pk__in=[unit.pk for unit in source_units]).update(
            source_unit_id=F("id")
        )
        source_unit_lookup.update(
            {unit.checksum: unit.id for unit in source_units if unit.id is not None}
        )
        self.restore_unit_metadata(source_units)
        self.restore_pending_unit_changes(
            data,
            actor=actor,
            units=source_units,
            pending_unit_change_map=pending_unit_change_map,
        )
        self.clear_unit_import_data(source_units)

    def restore_source_units(
        self,
        data: dict,
        *,
        actor: User,
        translation_lookup: dict,
        source_translation_id: int,
        pending_unit_change_map: dict[tuple[int, int], list[dict]] | None,
    ) -> dict[int, int]:
        source_unit_lookup: dict[int, int] = {}
        batch: list[Unit] = []
        for item in data["units"]:
            if item["translation_id"] != source_translation_id:
                continue
            batch.append(self.restore_unit(item, translation_lookup))
            if len(batch) >= self.IMPORT_BATCH_SIZE:
                self.restore_source_unit_batch(
                    batch,
                    data,
                    pending_unit_change_map,
                    source_unit_lookup,
                    actor=actor,
                )
                batch = []
        self.restore_source_unit_batch(
            batch, data, pending_unit_change_map, source_unit_lookup, actor=actor
        )
        return source_unit_lookup

    def restore_translation_units(
        self,
        data: dict,
        *,
        actor: User,
        translation_lookup: dict,
        source_translation_id: int,
        source_unit_lookup: dict[int, int],
        pending_unit_change_map: dict[tuple[int, int], list[dict]] | None,
    ) -> None:
        batch: list[Unit] = []
        for item in data["units"]:
            if item["translation_id"] == source_translation_id:
                continue
            batch.append(
                self.restore_unit(item, translation_lookup, source_unit_lookup)
            )
            if len(batch) >= self.IMPORT_BATCH_SIZE:
                self.restore_unit_batch(
                    batch, data, pending_unit_change_map, actor=actor
                )
                batch = []
        self.restore_unit_batch(batch, data, pending_unit_change_map, actor=actor)

    def restore_memory(self, zipfile: ZipFile, project: Project) -> None:
        memory = self.load_memory(zipfile)
        memory_batch: list[Memory] = []
        previous_identity: tuple[Any, ...] | None = None
        restored: Memory | None = None

        def flush_memory_batch() -> None:
            with transaction.atomic():
                Memory.objects.bulk_create(
                    memory_batch, batch_size=self.IMPORT_BATCH_SIZE
                )
                MemoryScope.objects.bulk_create_for_memories(memory_batch)
            memory_batch.clear()

        # A memory row's project and project-file records are emitted next to
        # each other by backup_memory(), while older backups contain at most one
        # project scope per row. Keep the current row outside the write batch so
        # both records merge even when they cross a batch boundary.
        for entry in memory:
            source_language = self.import_language(entry["source_language"])
            target_language = self.import_language(entry["target_language"])
            identity = (
                source_language.pk,
                target_language.pk,
                entry["origin"],
                entry["source"],
                entry.get("context", ""),
                entry["target"],
                entry.get("status", Memory.STATUS_ACTIVE),
            )
            if restored is None or identity != previous_identity:
                if restored is not None:
                    memory_batch.append(restored)
                    if len(memory_batch) >= self.IMPORT_BATCH_SIZE:
                        flush_memory_batch()
                restored = Memory(
                    origin=entry["origin"],
                    source=entry["source"],
                    context=entry.get("context", ""),
                    target=entry["target"],
                    source_language=source_language,
                    target_language=target_language,
                    status=entry.get("status", Memory.STATUS_ACTIVE),
                )
                restored.pending_scopes = []
                previous_identity = identity
            pending_scopes = cast("list[MemoryScope]", restored.pending_scopes)
            scope_type = (
                MemoryScope.SCOPE_PROJECT_FILE
                if entry.get("category") == CATEGORY_FILE
                else MemoryScope.SCOPE_PROJECT
            )
            if not any(scope.scope == scope_type for scope in pending_scopes):
                pending_scopes.append(
                    MemoryScope(
                        scope=scope_type,
                        project=project,
                    )
                )

        if restored is not None:
            memory_batch.append(restored)
        if memory_batch:
            flush_memory_batch()

        memory.clear()

    @staticmethod
    def get_accessible_linked_component(repo: str, actor: User) -> Component | None:
        try:
            linked_component = Component.objects.get_linked(repo)
        except (
            Component.DoesNotExist,
            Component.MultipleObjectsReturned,
            ValueError,
        ):
            return None
        if linked_component is None or linked_component.is_repo_link:
            return None
        if not actor.has_perm("component.edit", linked_component):
            return None
        return linked_component

    def configure_restored_repository(self, component: Component) -> None:
        if component.is_repo_link:
            return
        if self.full_slug_without_project(component) in self.restored_repositories:
            component.configure_repo(pull=False)
        else:
            component.log_warning(
                "repository metadata is missing or invalid in project backup; "
                "restored available files and translation data"
            )

    @staticmethod
    def find_managed_plural(language: Language, data: dict, path: str) -> Plural:
        local = language.plural_set.all() if language.pk else Plural.objects.none()
        if exact := local.filter(**data).first():
            return exact
        rule = local.find_by_preference(language, (data["source"],))
        if rule is not None and (
            rule.language_id == language.pk
            or all(getattr(rule, key) == value for key, value in data.items())
        ):
            return rule
        raise ValidationError(
            {
                path: gettext(
                    "No compatible plural rule for language %(language)s and plural source %(source)s."
                )
                % {"language": language.code, "source": data["source"]}
            }
        )

    @staticmethod
    def restore_plural(language: Language, data: dict[str, Any]) -> Plural:
        if data["source"] == Plural.SOURCE_CLDR_ZERO:
            # Generate current rules rather than resurrect a formula
            # from before a language-data update or plural migration.
            return ZeroCLDRPluralMixin.get_zero_plural(language)
        plural = language.plural_set.filter(**data).first()
        if plural is not None:
            return plural
        if data["source"] == Plural.SOURCE_DEFAULT:
            return language.plural
        if data["source"] in {Plural.SOURCE_MANUAL, Plural.SOURCE_GETTEXT}:
            return language.plural_set.create(**data)
        rule = ProjectBackup.find_managed_plural(language, data, language.code)
        return rule.for_language(language)

    def restore_component(
        self, zipfile: ZipFile, data: dict, actor: User, changes: list[Change]
    ) -> bool:
        from weblate.trans.models.source import source_project_gate  # ruff: ignore[import-outside-top-level]

        if self.project is None:
            raise TypeError
        with source_project_gate([self.project.pk], exclusive=True):
            return self._restore_component(zipfile, data, actor, changes)

    def restore_glossary_term_proposals(
        self, component: Component, translations: list[Translation], data: dict
    ) -> None:
        from weblate.glossary.models import GlossaryTermProposal  # ruff: ignore[import-outside-top-level]

        if not (proposals := data.get("glossary_term_proposals")):
            return
        by_language = {
            translation.language_code: translation for translation in translations
        }
        source_translation = component.source_translation
        restored = []
        identities = set()
        for item in proposals:
            target_language = item["translation_language"]
            translation = by_language.get(target_language) if target_language else None
            if target_language is not None and (
                translation is None or translation.is_source
            ):
                raise ValidationError(
                    gettext(
                        "A glossary proposal references an invalid target language."
                    )
                )
            identity = source_translation.get_new_unit_id_hash(
                item["source"], item["context"]
            )
            if identity in identities:
                raise ValidationError(
                    gettext("The backup contains duplicate glossary term proposals.")
                )
            identities.add(identity)
            restored.append(
                GlossaryTermProposal(
                    component=component,
                    **(
                        self.restore_with_user({"user": item["user"]})
                        if item["user"]
                        else {}
                    ),
                    target_translation=translation,
                    source=item["source"],
                    context=item["context"],
                    explanation=item["explanation"],
                    target=item["target"],
                    another_meaning=item["another_meaning"],
                    timestamp=item["timestamp"],
                    id_hash=identity,
                )
            )
        GlossaryTermProposal.objects.bulk_create(restored)

    def check_retained_files(self, component: Component, original_slug: str) -> None:
        # Confirm the preview against the restored checkout, including project
        # aliases, language filters and files absent from the translation table.
        filename = f"{self.COMPONENTS_PREFIX}{original_slug}.json"
        if not (targets := self.duplicate_targets.get(filename)):
            return
        owner = component.effective_repo_component
        if (
            owner.project_id == component.project_id
            and self.full_slug_without_project(owner)
            not in self.repositories_with_worktree_files
        ):
            # A data-only backup has no checkout against which to verify the preview.
            return
        expected = {
            item["language"]: item["kept_filename"] for item in targets.values()
        }

        actual: dict[str, str] = {}
        for path in component.get_mask_matches(raise_on_timeout=True):
            code = component.get_language_alias(component.get_lang_code(path))
            resolved = Language.objects.auto_get_or_create(code, create=False)
            if resolved.code in expected:
                actual.setdefault(resolved.code, path)
        if actual != expected:
            raise ValidationError(
                {
                    original_slug: gettext(
                        "Repository scan order does not match the duplicate translations in the preview."
                    )
                }
            )

    def _restore_component(
        self,
        zipfile: ZipFile,
        data: dict,
        actor: User,
        changes: list[Change],
    ) -> bool:
        if self.project is None:
            raise TypeError
        original_slug = self.get_component_backup_slug(data["component"])
        kwargs = data["component"].copy()
        self.import_inherited_settings(kwargs)
        source_language = kwargs["source_language"] = self.import_language(
            kwargs["source_language"]
        )

        # Fixup linked components
        if kwargs["repo"].startswith("weblate:"):
            old_slug = f"weblate://{self.data['project']['slug']}/"
            new_slug = f"weblate://{self.project.slug}/"
            kwargs["repo"] = kwargs["repo"].replace(old_slug, new_slug)
            linked_component = self.get_accessible_linked_component(
                kwargs["repo"], actor
            )
            if linked_component is None:
                self.skipped_components.append(original_slug)
                return False
            kwargs["linked_component"] = linked_component

        if "category" in kwargs:
            kwargs["category"] = self.categories_cache[kwargs["category"]]

        if self.public_only_restore and kwargs["restricted"]:
            kwargs["restricted"] = False
            self.components_made_public.append(original_slug)

        component = Component(project=self.project, **kwargs)
        # Trigger pre_save to update git export URL
        pre_save.send(
            sender=component.__class__,
            instance=component,
            raw=False,
            using=None,
            update_fields=None,
        )

        if component.file_format in {"po", "po-mono"} and (
            "file_format_params" not in kwargs
            or kwargs["file_format_params"].get("po_set_language_team") is None
        ):
            # fallback to project setting if not set in backup
            component.file_format_params["po_set_language_team"] = (
                self.set_language_team_project
            )
        # Use bulk create to avoid triggering save() and any post_save signals
        component = Component.objects.bulk_create([component])[0]

        self.check_retained_files(component, original_slug)

        # Create translations
        translations = []
        source_translation_id = -1
        for item in data["translations"]:
            language = self.import_language(item["language_code"])
            plural = self.restore_plural(language, item["plural"])
            translation = Translation(
                component=component,
                filename=item["filename"],
                language_code=item["language_code"],
                language=language,
                plural=plural,
                revision=item["revision"],
            )
            translation.sync_readonly_check_flag(save=False)
            translation.original_id = item["id"]
            if language == source_language:
                source_translation_id = item["id"]
            translations.append(translation)
        translations = Translation.objects.bulk_create(translations)
        translation_lookup = {
            translation.original_id: translation for translation in translations
        }

        self.restore_glossary_term_proposals(component, translations, data)

        pending_unit_change_map = self.get_pending_unit_change_map(data)

        # Create source units first so translation units can link to them.
        source_unit_lookup = self.restore_source_units(
            data,
            actor=actor,
            translation_lookup=translation_lookup,
            source_translation_id=source_translation_id,
            pending_unit_change_map=pending_unit_change_map,
        )

        # Create translation units in batches to avoid keeping all Unit objects
        # in memory for components with many languages.
        self.restore_translation_units(
            data,
            actor=actor,
            translation_lookup=translation_lookup,
            source_translation_id=source_translation_id,
            source_unit_lookup=source_unit_lookup,
            pending_unit_change_map=pending_unit_change_map,
        )
        data["units"].clear()

        # Create screenshots
        screenshots = []
        for item in data["screenshots"]:
            screenshot = Screenshot(
                name=item["name"],
                translation=translation_lookup[item["translation_id"]],
                **self.restore_with_user({"user": item["user"]}),
                timestamp=item["timestamp"],
            )
            member_name = f"screenshots/{item['image']}"
            with zipfile.open(member_name) as handle:
                restored_image = File(
                    BytesIO(handle.read(settings.ALLOWED_ASSET_SIZE + 1)),
                    name=os.path.basename(item["image"]),
                )
            image_name = normalize_screenshot_filename(restored_image)
            restored_image.name = image_name
            Screenshot.validate_image_file(restored_image)
            screenshot.image.save(image_name, restored_image, save=False)
            if screenshot.image.name is not None:
                self.created_media.append(
                    (screenshot.image.storage, screenshot.image.name)
                )
            screenshot.import_data = item
            screenshots.append(screenshot)

        screenshots = Screenshot.objects.bulk_create(screenshots)
        if screenshots:
            schedule_unused_screenshot_check(component.pk)
        for screenshot in screenshots:
            schedule_ocr(screenshot.pk)
            if screenshot.import_data["units"]:
                screenshot.units.set(
                    screenshot.translation.unit_set.filter(
                        id_hash__in=[
                            checksum_to_hash(id_hash)
                            for id_hash in screenshot.import_data["units"]
                        ]
                    )
                )

        # Trigger checks update, the implementation might have changed
        transaction.on_commit(component.schedule_update_checks, robust=True)

        self.configure_restored_repository(component)

        from weblate.trans.models.source import reconcile_component_parents  # ruff: ignore[import-outside-top-level]

        # Restored unit metadata can refer to workflows absent from the new project.
        reconcile_component_parents(component)

        changes.append(
            Change(
                component=component,
                action=ActionEvents.COMPONENT_RESTORE,
                user=actor,
                author=actor,
                details={"original_slug": original_slug},
            )
        )

        # Update cache
        self.components_cache[self.full_slug_without_project(component)] = component
        return True

    def create_language_cache(self) -> None:
        if not self.languages_cache:
            self.languages_cache = {lang.code: lang for lang in Language.objects.all()}

    def import_language(self, code: str) -> Language:
        self.create_language_cache()
        try:
            return self.languages_cache[code]
        except KeyError:
            self.languages_cache[code] = language = Language.objects.auto_get_or_create(
                code
            )
            return language

    def restore_categories(
        self, categories: list[dict], parent_category: Category | None = None
    ) -> None:
        category_objs = []
        child_categories = []
        for category in categories:
            kwargs = category.copy()
            child_categories.append(kwargs.pop("categories"))
            self.import_inherited_settings(kwargs)
            kwargs["category"] = parent_category
            kwargs["project"] = self.project
            category_objs.append(Category(**kwargs))
        category_objs = Category.objects.bulk_create(category_objs)
        for nested_categories, obj in zip(
            child_categories, category_objs, strict=False
        ):
            self.categories_cache[self.full_slug_without_project(obj)] = obj
            self.restore_categories(nested_categories, obj)

    def validate_repository_integrations(
        self, workspace: Workspace | None, *, actor: User | None
    ) -> list[str]:
        """Validate integration-managed repositories for the restore destination."""
        # Like archive validation, use an in-memory project for model checks.
        project = Project(pk=-1, workspace=workspace)
        repositories: set[str] = set()
        for filename, data in self.component_data.items():
            component = data["component"]
            if VCS_REGISTRY[component["vcs"]].manual_component_creation:
                continue
            candidate = Component(
                project=project,
                vcs=component["vcs"],
                repo=component["repo"],
                branch=component["branch"],
            )
            if candidate.is_repo_link:
                continue
            if (
                not repositories
                and actor is not None
                and workspace is not None
                and not user_can_use_integration_in_workspace(actor, workspace)
            ):
                raise ValidationError(
                    {
                        f"{filename}.component.repo": gettext(
                            "You cannot use GitLab connections in this workspace."
                        )
                        if component["vcs"] == "gitlab-integration"
                        else gettext(
                            "You cannot use GitHub App installations in this workspace."
                        )
                    }
                )
            try:
                candidate.clean_repository_integration()
            except ValidationError as error:
                raise self.contextualize_validation_error(
                    error, f"{filename}.component"
                ) from error
            repositories.add(candidate.repo)
        return sorted(repositories)

    def restore(
        self,
        project_name: str,
        project_slug: str,
        user: User,
        billing: Billing | None = None,
        workspace: Workspace | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        *,
        duplicate_scope: str = "",
        approved_repositories: list[str] | None = None,
    ) -> Project:
        if not self.filename:
            msg = "Need a filename string."
            raise ValueError(msg)
        if not self.validated:
            msg = "Project backup has to be validated before restore."
            raise ValueError(msg)

        self.restore_actor = user
        self.user_cache.clear()
        self.author_claims.clear()
        self.author_claims_by_user.clear()
        self.conflicting_bot_names.clear()
        self.pending_usernames.clear()
        self.unmapped_usernames.clear()
        self.components_made_public.clear()
        self.public_only_restore = False
        self.skipped_components.clear()
        self.skipped_teams.clear()
        self.omitted_limited_admins = False
        self.renamed_teams.clear()
        self.created_media.clear()
        self.project = None
        self.languages_cache.clear()
        self.labels_map.clear()
        self.components_cache.clear()
        self.categories_cache.clear()
        self.restored_repositories.clear()
        self.repositories_with_worktree_files.clear()
        project_path = Path(Project(name=project_name, slug=project_slug).full_path)
        if project_path.exists():
            raise ValidationError(
                {"slug": [gettext("The project repository directory already exists.")]}
            )

        with ZipFile(self.filename, "r") as zipfile:
            self.validate_archive(
                zipfile,
                target_project_name=project_name,
                target_project_slug=project_slug,
                validate_roles=True,
            )
            repositories = self.validate_repository_integrations(
                workspace, actor=user if approved_repositories is None else None
            )
            if (
                approved_repositories is not None
                and repositories != approved_repositories
            ):
                raise ValidationError(
                    gettext(
                        "The repositories in this backup changed after import was authorized."
                    )
                )
            if self.duplicate_scope != duplicate_scope:
                raise ValidationError(
                    [
                        gettext("Review the duplicate translations before importing."),
                        *self.duplicate_warnings(),
                    ]
                )
            project_path_created = False
            try:
                project_path.mkdir(parents=True, exist_ok=False)
                project_path_created = True
                with transaction.atomic():
                    project = self.restore_validated(
                        zipfile,
                        project_name,
                        project_slug,
                        user,
                        billing=billing,
                        workspace=workspace,
                        progress_callback=progress_callback,
                    )
            except Exception:
                restore_committed = (
                    self.project is not None
                    and self.project.pk is not None
                    and Project.objects.filter(pk=self.project.pk).exists()
                )
                if not restore_committed:
                    for storage, name in reversed(self.created_media):
                        try:
                            storage.delete(name)
                        except Exception as error:
                            warnings.warn(
                                f"Could not remove restored media {name!r}: {error}",
                                RuntimeWarning,
                                stacklevel=2,
                            )
                    if project_path_created and project_path.exists():
                        remove_tree(project_path, ignore_errors=True)
                raise

        self.created_media.clear()
        return project

    def restore_validated(
        self,
        zipfile: ZipFile,
        project_name: str,
        project_slug: str,
        user: User,
        *,
        billing: Billing | None,
        workspace: Workspace | None,
        progress_callback: Callable[[int, int], None] | None,
    ) -> Project:
        """Apply a fully validated restore plan inside a database transaction."""
        workspace_id = workspace.pk if workspace is not None else None
        if workspace_id is None and billing is not None:
            workspace_id = billing.workspace_id
        if workspace_id is not None and "weblate.billing" in settings.INSTALLED_APPS:
            # ruff: ignore[import-outside-top-level]
            from weblate.billing.models import Billing

            billing = Billing.objects.lock_project_creation(workspace_id)
        self.public_only_restore = (
            billing is not None and not billing.plan.change_access_control
        )
        restore_changes: list[Change] = []

        kwargs = self.data["project"].copy()
        kwargs["name"] = project_name
        kwargs["slug"] = project_slug
        self.import_inherited_settings(kwargs)
        if workspace is not None:
            for field in INHERITABLE_COMPONENT_FLAGS:
                kwargs[field] = False
            kwargs["workspace"] = workspace
        # The attribute is present in legacy backups prior to 5.17.1.
        self.set_language_team_project = kwargs.pop("set_language_team", False)
        self.project = project = Project.objects.create(**kwargs)

        project.post_create(user, billing)

        labels = Label.objects.bulk_create(
            Label(project=project, **entry)
            for entry in self.data["labels"]
            if entry["name"] != "Source needs review" or not self.legacy_source_labels
        )
        self.labels_map = {label.name: label for label in labels}
        SavedSearch.objects.bulk_create(
            SavedSearch(project=project, **entry)
            for entry in self.data.get("saved_searches", [])
        )
        if "categories" in self.data:
            self.restore_categories(self.data["categories"], None)

        self.restore_memory(zipfile, project)

        project_path = Path(project.full_path)
        extracted_repositories: set[str] = set()

        def skip_vcs_member(info: ZipInfo) -> bool:
            if info.is_dir() or not info.filename.startswith(self.VCS_PREFIX):
                return True
            path = info.filename[self.VCS_PREFIX_LEN :]
            component = self.get_vcs_component(path)
            if component is None:
                return True
            repository_path = path.removeprefix(component).lstrip("/")
            return path != os.path.normpath(path) or not self.is_safe_vcs_path(
                repository_path, self.component_vcs[component]
            )

        def vcs_member_name(info: ZipInfo) -> str:
            return info.filename[self.VCS_PREFIX_LEN :]

        budget = ZipExtractionBudget(
            max_bytes=self.get_limit(
                "PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE",
                self.MAX_TOTAL_UNCOMPRESSED_SIZE,
            )
        )
        for info, targetpath in iter_safe_zip_members(
            zipfile,
            project_path,
            skip_member=skip_vcs_member,
            member_name=vcs_member_name,
        ):
            extract_zip_member(zipfile, info, targetpath, budget=budget)
            path = vcs_member_name(info)
            component = self.get_vcs_component(path)
            if component is not None:
                extracted_repositories.add(component)
                backend = self.component_vcs[component]
                root_entry = path.removeprefix(f"{component}/").partition("/")[0]
                if not (
                    backend
                    and backend.metadata_dir_name
                    and root_entry.casefold() == backend.metadata_dir_name.casefold()
                ):
                    self.repositories_with_worktree_files.add(component)
            if path.endswith(".git/packed-refs"):
                git_refs_dir = targetpath.parent / "refs"
                git_refs_dir.mkdir(parents=True, exist_ok=True)

        self.finalize_restored_repositories(project_path, extracted_repositories)

        self.load_components(
            zipfile,
            do_restore=True,
            actor=user,
            changes=restore_changes,
            progress_callback=progress_callback,
        )

        # Components have to exist before restored memory can be attributed.
        # ruff: ignore[import-outside-top-level]
        from weblate.memory.tasks import attribute_memory_scope_queryset

        attribute_memory_scope_queryset(
            MemoryScope.objects.using("default").filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=project,
                source_component__isnull=True,
            )
        )

        if "teams" in self.data:
            self.restore_teams(self.data["teams"])

        self.finish_author_invitations()

        restore_changes.append(
            Change(
                project=project,
                action=ActionEvents.PROJECT_RESTORE,
                user=user,
                author=user,
                details=self.get_restore_history_details(),
            )
        )
        Change.objects.bulk_create(restore_changes, batch_size=500)
        return project

    def store_for_import(self) -> str:
        backup_dir = data_path(PROJECTBACKUP_PREFIX) / "import"
        backup_dir.mkdir(parents=True, exist_ok=True)

        # self.fileio is a file object from upload here
        if self.fileio is None or isinstance(self.fileio, str):
            msg = "Need a file object."
            raise TypeError(msg)
        self.fileio.seek(0)

        timestamp = int(timezone.now().timestamp())
        while (filename := backup_dir / f"{timestamp}.zip").exists():
            timestamp += 1

        with filename.open("xb") as target:
            copyfileobj(self.fileio, target)

        return filename.as_posix()
