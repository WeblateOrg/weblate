# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol, cast

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext

from weblate.accounts.avatar import get_user_display
from weblate.logger import LOGGER
from weblate.utils.data import data_dir
from weblate.utils.files import remove_tree
from weblate.vcs.base import RepositoryError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from contextlib import ExitStack
    from uuid import UUID

    from django.contrib.auth.models import AnonymousUser
    from django.db.models import Model

    from weblate.auth.models import User
    from weblate.trans.models import Category, Component, Project


class _HasUser(Protocol):
    @property
    def user(self) -> User | None: ...


class _HasOptionalId(Protocol):
    @property
    def id(self) -> int | UUID | None: ...


class _HasComponentCategoryAttrs(Protocol):
    @property
    def category(self) -> Category | None: ...

    @property
    def project(self) -> Project: ...

    @property
    def id(self) -> int | None: ...

    @property
    def slug(self) -> str: ...

    @property
    def name(self) -> str: ...

    def _clean_unique_together(self, field: str, msg: str, lookup: str) -> None: ...


class URLPathObject(Protocol):
    def get_url_path(self) -> Sequence[str]: ...


class BaseURLMixin:
    def get_url_path(self) -> Sequence[str]:
        raise NotImplementedError

    @cached_property
    def full_slug(self) -> str:
        return "/".join(self.get_url_path())


class URLMixin(BaseURLMixin):
    """Mixin for models providing standard shortcut API for few standard URLs."""

    def get_absolute_url(self) -> str:
        return reverse("show", kwargs={"path": self.get_url_path()})


class LoggerMixin(BaseURLMixin):
    """Mixin for models with logging."""

    def log_hook(
        self,
        level: str,
        msg: str,
        *args,
        sensitive: bool = False,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ) -> None:
        return

    def log_debug(self, msg, *args):
        self.log_hook("DEBUG", msg, *args)
        return LOGGER.debug(f"{self.full_slug}: {msg}", *args)

    def log_info(
        self,
        msg,
        *args,
        sensitive: bool = False,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ):
        self.log_hook(
            "INFO",
            msg,
            *args,
            sensitive=sensitive,
            public_message=public_message,
            dependencies=dependencies,
        )
        return LOGGER.info(f"{self.full_slug}: {msg}", *args)

    def log_warning(
        self,
        msg,
        *args,
        sensitive: bool = False,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ):
        self.log_hook(
            "WARNING",
            msg,
            *args,
            sensitive=sensitive,
            public_message=public_message,
            dependencies=dependencies,
        )
        return LOGGER.warning(f"{self.full_slug}: {msg}", *args)

    def log_error(
        self,
        msg,
        *args,
        sensitive: bool = True,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ):
        self.log_hook(
            "ERROR",
            msg,
            *args,
            sensitive=sensitive,
            public_message=public_message,
            dependencies=dependencies,
        )
        return LOGGER.error(f"{self.full_slug}: {msg}", *args)


class RepositoryPathError(ValueError):
    """Repository storage path crosses a forbidden filesystem boundary."""


class RepositoryStorageMoveError(ValidationError):
    def __init__(self) -> None:
        super().__init__(
            gettext("Finish repository recovery before moving the repository.")
        )


class PathMixin(LoggerMixin, URLMixin):
    """Mixin for models with path manipulations."""

    def _get_path(self) -> str:
        """Actual calculation of path."""
        root = Path(data_dir("vcs")).resolve()
        path = root.joinpath(*self.get_url_path())
        resolved = path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as error:
            msg = f"Object path escapes the VCS directory: {resolved}"
            raise RepositoryPathError(msg) from error
        if resolved != path:
            # Symlinks below the VCS directory can only come from repository
            # content and would alias the storage of another object.
            msg = f"Object path contains a symbolic link: {path}"
            raise RepositoryPathError(msg)
        return path.as_posix()

    @cached_property
    def full_path(self) -> str:
        return self._get_path()

    def invalidate_path_cache(self) -> None:
        if "full_path" in self.__dict__:
            del self.__dict__["full_path"]

    def prepare_storage_move(
        self, old: PathMixin, stack: ExitStack, components: Iterable[Component]
    ) -> None:
        """Recover the checkouts at their original paths and keep them locked."""
        if (
            getattr(self, "is_repo_link", False)
            or getattr(old, "is_repo_link", False)
            or old.full_path == self._get_path()
        ):
            return
        for component in components:
            repository = component.repository
            try:
                stack.enter_context(repository.lock)
                repository.check_storage_move()
            except RepositoryError as error:
                raise RepositoryStorageMoveError from error

    def check_rename(
        self, old, validate=False, *, moved_paths: list[tuple[str, str]] | None = None
    ) -> bool:
        """Detect slug changes and possibly renames underlying directory."""
        # No moving for links
        if getattr(self, "is_repo_link", False) or getattr(old, "is_repo_link", False):
            return False

        old_path = old.full_path
        # Invalidate path cache (otherwise we would still get old path)
        self.invalidate_path_cache()
        new_path = self.full_path

        if old_path != new_path:
            if validate:
                # Patch using old path for validation
                # the actual rename happens only on save
                self.__dict__["full_path"] = old_path
                return True

            self.log_info(
                "path changed from %s to %s",
                old_path,
                new_path,
                sensitive=True,
                public_message="Updating repository storage path.",
            )
            if os.path.exists(old_path):
                self.log_info(
                    'renaming "%s" to "%s"', old_path, new_path, sensitive=True
                )
                new_parent = os.path.dirname(new_path)
                if not os.path.exists(new_parent):
                    os.makedirs(new_parent)
                if os.path.lexists(new_path):
                    self.log_info(
                        'removing stale target "%s"', new_path, sensitive=True
                    )
                    if os.path.isdir(new_path) and not os.path.islink(new_path):
                        remove_tree(new_path)
                    else:
                        os.unlink(new_path)
                try:
                    os.rename(old_path, new_path)
                except FileNotFoundError:
                    if os.path.exists(old_path) or not os.path.exists(new_path):
                        raise
                    self.log_info(
                        'source path "%s" disappeared during rename',
                        old_path,
                        sensitive=True,
                    )
                if moved_paths is not None:
                    moved_paths.append((old_path, new_path))
            return True
        return False

    def create_path(self) -> bool:
        """Create the data directory and report whether this call created it."""
        path = self.full_path
        if not os.path.exists(path):
            os.makedirs(path)
            return True
        return False


class UserDisplayMixin:
    def get_user_display(
        self: _HasUser, icon: bool = True, *, viewer: User | AnonymousUser | None = None
    ):
        from weblate.accounts.visibility import can_view_contributor  # ruff: ignore[import-outside-top-level]

        if not can_view_contributor(viewer, cast("Model", self)):
            return gettext("Contributor")
        return get_user_display(self.user, icon, link=True, viewer=viewer)

    def get_user_text_display(
        self: _HasUser, *, viewer: User | AnonymousUser | None = None
    ):
        return UserDisplayMixin.get_user_display(self, icon=False, viewer=viewer)


class CacheKeyMixin:
    @cached_property
    def cache_key(self: _HasOptionalId) -> str:
        return f"{self.__class__.__name__}-{self.id}"


class ComponentCategoryMixin:
    def validate_creation_parent(self: _HasComponentCategoryAttrs, using: str) -> None:
        """Reject a parent moved since the caller resolved the destination."""
        if self.category is None:
            return
        from weblate.trans.models.category import Category  # ruff: ignore[import-outside-top-level]

        current = Category.objects.using(using).filter(pk=self.category.pk).first()
        if (
            current is None
            or current.project_id != self.project.pk
            or current.get_url_path() != self.category.get_url_path()
        ):
            raise ValidationError(
                {
                    "category": gettext(
                        "The parent category has changed. Please try again."
                    )
                }
            )

    def _clean_unique_together(
        self: _HasComponentCategoryAttrs, field: str, msg: str, lookup: str
    ) -> None:
        is_component = self.__class__.__name__ == "Component"
        component_field = "slug__iexact" if is_component and field == "slug" else field
        if self.category:
            matching_components = self.category.component_set.filter(
                **{component_field: lookup}
            )
            matching_categories = self.category.category_set.filter(**{field: lookup})
        else:
            matching_components = self.project.component_set.filter(
                category=None, **{component_field: lookup}
            )
            matching_categories = self.project.category_set.filter(
                category=None, **{field: lookup}
            )

        if self.id:
            if is_component:
                matching_components = matching_components.exclude(pk=self.id)
            else:
                matching_categories = matching_categories.exclude(pk=self.id)

        if matching_categories.exists() or matching_components.exists():
            raise ValidationError({field: msg})

    def clean_unique_together(self: _HasComponentCategoryAttrs) -> None:
        self._clean_unique_together(
            "slug",
            gettext(
                "Component or category with the same URL slug already exists at this level."
            ),
            self.slug,
        )
        self._clean_unique_together(
            "name",
            gettext(
                "Component or category with the same name already exists at this level."
            ),
            self.name,
        )


class LockMixin:
    is_lockable: ClassVar[bool] = False
    lockable_count: ClassVar[bool] = False

    @property
    def locked(self) -> bool:
        return False

    def can_unlock(self) -> bool:
        return self.locked

    def can_lock(self) -> bool:
        return not self.locked
