# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import os.path
import shutil
import sys
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tarfile import TarFile
from tempfile import mkdtemp
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import PropertyMock, patch

import social_core.backends.utils
from celery.backends.cache import CacheBackend
from celery.contrib.testing.tasks import ping  # type: ignore[import-untyped]
from celery.result import allow_join_result
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.management.color import no_style
from django.db import connection
from django.test.utils import modify_settings, override_settings
from django.utils import timezone
from django.utils.functional import cached_property

from weblate.addons.models import Addon
from weblate.auth.data import INTERNAL_BOT
from weblate.auth.models import User, bot_cache, get_anonymous
from weblate.billing.models import Billing, Invoice, Plan
from weblate.formats.models import FILE_FORMATS
from weblate.lang.models import Language, Plural
from weblate.machinery.models import MachineryInstallation
from weblate.trans.inherited_settings import INHERITABLE_COMPONENT_FLAGS
from weblate.trans.models import Category, Component, Project
from weblate.utils.celery import app
from weblate.utils.change_origin import acting_user_context, get_acting_user
from weblate.utils.data import data_dir
from weblate.utils.files import remove_tree
from weblate.utils.lock import LockScope
from weblate.vcs.git import GitRepository, git_protocol_config
from weblate.vcs.models import VCS_REGISTRY

if TYPE_CHECKING:
    from collections.abc import Generator

# Directory holding test data
TEST_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

REPOWEB_URL = "https://nonexisting.weblate.org/blob/main/{{filename}}#L{{line}}"

TESTPASSWORD = make_password("testpassword")

TEST_REPOSITORY_HOST = "vcs-fixture.invalid"
TEST_VCS_ALLOW_SCHEMES = frozenset({"file", "https", "ssh"})


def can_lock_repository(component_id: int, *, shared: bool = False) -> bool:
    """Probe from a separate session. Autocommit releases the lock after the query."""
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            statement = (
                "SELECT pg_try_advisory_xact_lock_shared(%s, %s)"
                if shared
                else "SELECT pg_try_advisory_xact_lock(%s, %s)"
            )
            cursor.execute(statement, [LockScope.REPOSITORY.value, component_id])
            return cursor.fetchone()[0]
    finally:
        other.close()


def fixup_languages_seq() -> None:
    # Reset sequence for Language and Plural objects as
    # we're manipulating with them in FixtureTestCase.setUpTestData
    # and that seems to affect sequence for other tests as well
    # on some PostgreSQL versions (probably sequence is not rolled back
    # in a transaction).
    commands = connection.ops.sequence_reset_sql(no_style(), [Language, Plural])
    if commands:
        with connection.cursor() as cursor:
            for sql in commands:
                cursor.execute(sql)
    # Invalidate object cache for languages
    Language.objects.flush_object_cache()


def clear_users_cache() -> None:
    # Clear anonymous user prototype
    get_anonymous.cache_clear()
    # Clear bot cache
    bot_cache.get({}).clear()


def wait_for_celery(timeout=10) -> None:
    with allow_join_result():
        ping.delay().get(timeout=timeout)


def get_optional_path(filename: str | None) -> Path:
    """Return path for filename expected to be present in tests."""
    assert filename is not None
    return Path(filename)


def get_test_file(name) -> str:
    """Return filename of test file."""
    return os.path.join(TEST_DATA, name)


def create_test_user() -> User:
    return User.objects.create(
        username="testuser",
        email="weblate@example.org",
        password=TESTPASSWORD,
        full_name="Weblate Test",
    )


def get_test_actor(test_case: object) -> User:
    """Reuse an explicit history actor within a single test instance."""
    actor: User | None = vars(test_case).get("_history_fixture_actor")
    if actor is not None:
        return actor
    actor, created = User.objects.get_or_create(
        username="test-history",
        defaults={
            "email": "test-history@example.org",
            "full_name": "History fixture",
            "is_active": False,
            "is_bot": True,
            "kind": INTERNAL_BOT,
            "password": "!",
        },
    )
    if not created and actor.kind != INTERNAL_BOT:
        User.objects.filter(pk=actor.pk).update(kind=INTERNAL_BOT)
        actor.kind = INTERNAL_BOT
    vars(test_case)["_history_fixture_actor"] = actor
    return actor


def create_test_addon(*, acting_user: User, **kwargs) -> Addon:
    """Persist an add-on fixture with an explicit actor."""
    addon = Addon(**kwargs)
    with acting_user_context(acting_user):
        addon.save(force_insert=True)
    return addon


def create_another_user(suffix: str = "") -> User:
    return User.objects.create(
        username=f"jane{suffix}",
        email=f"jane.doe{suffix}@example.org",
        password=TESTPASSWORD,
        full_name=f"Jane Doe{suffix}",
    )


@contextmanager
def store_eager_results() -> Generator[None]:
    """Make eager task results available for polling through the API."""
    with (
        override_settings(CELERY_TASK_STORE_EAGER_RESULT=True),
        patch.object(
            type(app),
            "backend",
            new_callable=PropertyMock,
            return_value=CacheBackend(app=app, backend="memory"),
        ),
    ):
        yield


@contextmanager
def allow_git_file_transport() -> Generator[None, None, None]:
    """Allow Git fixture rewrites to file URLs without changing URL validation."""

    def fixture_protocol_config() -> Generator[tuple[str, str], None, None]:
        for key, value in git_protocol_config():
            yield key, "always" if key == "protocol.file.allow" else value

    with patch("weblate.vcs.git.git_protocol_config", fixture_protocol_config):
        yield


class RepoTestMixin:
    """Mixin for testing with test repositories."""

    # ruff: ignore[mutable-class-default]
    updated_base_repos: set[str] = set()
    CREATE_GLOSSARIES: bool = False
    _git_file_transport_enabled: bool = False

    local_repo_path = "local:"

    @contextmanager
    def fixture_actor_context(self) -> Generator[None, None, None]:
        """Scope standalone fixtures locally and test case fixtures until cleanup."""
        context = acting_user_context(get_acting_user() or get_test_actor(self))
        if isinstance(self, TestCase):
            self.enterContext(context)
            yield
        else:
            with context:
                yield

    def optional_extract(self, output, tarname) -> None:
        """
        Extract test repository data if needed.

        Checks whether directory exists or is older than archive.
        """
        tarname = get_test_file(tarname)

        if not os.path.exists(output) or os.path.getmtime(output) < os.path.getmtime(
            tarname
        ):
            # Remove directory if outdated
            if os.path.exists(output):
                remove_tree(output)

            # Extract new content
            with TarFile(tarname) as tar:
                # ruff: ignore[tarfile-unsafe-members]
                tar.extractall(settings.DATA_DIR)

            # Update directory timestamp
            os.utime(output, None)
        self.updated_base_repos.add(output)

    @staticmethod
    def get_repo_path(name) -> str:
        return os.path.join(settings.DATA_DIR, name)

    @property
    def git_base_repo_path(self) -> str:
        path = self.get_repo_path("test-base-repo.git")
        if path not in self.updated_base_repos:
            self.optional_extract(path, "test-base-repo.git.tar")
        return path

    @cached_property
    def git_repo_path(self) -> str:
        return self._copy_test_repo("test-repo.git", self.git_base_repo_path)

    @property
    def mercurial_base_repo_path(self) -> str:
        path = self.get_repo_path("test-base-repo.hg")
        if path not in self.updated_base_repos:
            self.optional_extract(path, "test-base-repo.hg.tar")
        return path

    @cached_property
    def mercurial_repo_path(self) -> str:
        return self._copy_test_repo("test-repo.hg", self.mercurial_base_repo_path)

    @property
    def subversion_base_repo_path(self) -> str:
        path = self.get_repo_path("test-base-repo.svn")
        if path not in self.updated_base_repos:
            self.optional_extract(path, "test-base-repo.svn.tar")
        return path

    @cached_property
    def subversion_repo_path(self) -> str:
        return self._copy_test_repo("test-repo.svn", self.subversion_base_repo_path)

    def _copy_test_repo(self, repo_name: str, base_repo_path: str) -> str:
        path = self.get_repo_path(repo_name)
        if os.path.exists(path):
            remove_tree(path)
        shutil.copytree(base_repo_path, path)
        return path

    def clone_test_repos(self) -> None:
        # Repository copies are created lazily on access. Reset cached paths and
        # project working directories so each test gets a fresh checkout without
        # eagerly touching Mercurial/Subversion fixtures for the common git-only
        # path.
        keys = ["git_repo_path", "mercurial_repo_path", "subversion_repo_path"]
        for key in keys:
            if key in self.__dict__:
                del self.__dict__[key]

        # Remove possibly existing project directories
        test_repo_path = os.path.join(settings.DATA_DIR, "vcs")
        if os.path.exists(test_repo_path):
            remove_tree(test_repo_path)
        os.makedirs(test_repo_path)

    def create_project(
        self, name: str = "Test", slug: str = "test", **kwargs
    ) -> Project:
        """Create test project."""
        project = Project(
            name=name, slug=slug, web="https://nonexisting.weblate.org/", **kwargs
        )
        with self.fixture_actor_context():
            project.save()
        self.addCleanup(remove_tree, project.full_path, True)
        return project

    def create_category(self, project: Project, **kwargs) -> Category:
        """Create test category."""
        category = Category(
            name="Test category", slug="test-category", project=project, **kwargs
        )
        with self.fixture_actor_context():
            category.save()
        return category

    @staticmethod
    def format_file_url(path: str) -> str:
        """Format a filesystem path as a file URL."""
        if sys.platform != "win32":
            return f"file://{path}"
        return "file:///{}".format(path.replace("\\", "/"))

    def format_test_repo_url(self, path: str, vcs: str = "git") -> str:
        """Expose a local test repository using a production-safe URL."""
        if vcs != "git":
            return self.format_file_url(path)

        resolved = Path(path).resolve()
        digest = sha256(str(resolved).encode()).hexdigest()
        url = f"https://{TEST_REPOSITORY_HOST}/{digest}"
        config = Path(data_dir("home"), ".gitconfig")
        config.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(self, TestCase) and not self._git_file_transport_enabled:
            self.enterContext(allow_git_file_transport())
            self._git_file_transport_enabled = True
        GitRepository.git_config_update(
            config,
            (f'url "{resolved.as_uri()}"', "insteadOf", url),
        )
        return url

    def _create_component(
        self,
        file_format: str,
        mask: str,
        template: str = "",
        new_base: str = "",
        vcs: str = "git",
        branch: str | None = None,
        **kwargs,
    ) -> Component:
        """Create real test component."""
        if file_format not in FILE_FORMATS:
            self.skipTest(f"File format {file_format} is not supported!")
        if "project" not in kwargs:
            kwargs["project"] = self.create_project()

        repo = push = self.format_test_repo_url(getattr(self, f"{vcs}_repo_path"), vcs)
        if vcs not in VCS_REGISTRY:
            self.skipTest(f"VCS {vcs} not available!")

        if "new_lang" not in kwargs:
            kwargs["new_lang"] = "contact"

        if "push_on_commit" not in kwargs:
            kwargs["push_on_commit"] = False
        for field in INHERITABLE_COMPONENT_FLAGS:
            kwargs.setdefault(field, False)

        if "name" not in kwargs:
            kwargs["name"] = "Test"
        kwargs["slug"] = kwargs["name"].lower()

        if "manage_units" not in kwargs and template:
            kwargs["manage_units"] = True

        if branch is None:
            if repo.startswith("weblate://"):
                branch = ""
            elif vcs == "subversion":
                branch = "master"
            else:
                branch = VCS_REGISTRY[vcs].get_remote_branch(repo)

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            component = Component(
                repo=repo,
                push=push,
                branch=branch,
                filemask=mask,
                template=template,
                file_format=file_format,
                repoweb=REPOWEB_URL,
                new_base=new_base,
                vcs=vcs,
                **kwargs,
            )
            with self.fixture_actor_context():
                component.save()
            return component

    @staticmethod
    def configure_mt() -> None:
        for engine in ["weblate", "weblate-translation-memory"]:
            MachineryInstallation.objects.get_or_create(
                engine=engine, workspace=None, project=None
            )

    def create_component(self) -> Component:
        """Create test component."""
        return self.create_po()

    def create_po(self, **kwargs) -> Component:
        return self._create_component("po", "po/*.po", **kwargs)

    def create_po_branch(self) -> Component:
        return self._create_component("po", "translations/*.po", branch="translations")

    def create_po_push(self) -> Component:
        return self.create_po(push_on_commit=True)

    def create_po_empty(self, project=None) -> Component:
        kwargs = {"new_base": "po-empty/hello.pot", "new_lang": "add"}
        if project:
            kwargs["project"] = project

        return self._create_component("po", "po-empty/*.po", **kwargs)

    def create_po_mercurial(self) -> Component:
        return self.create_po(vcs="mercurial")

    def create_po_mercurial_branch(self) -> Component:
        return self._create_component(
            "po", "translations/*.po", branch="translations", vcs="mercurial"
        )

    def create_po_svn(self) -> Component:
        return self.create_po(vcs="subversion")

    def create_po_new_base(self, **kwargs) -> Component:
        return self.create_po(new_base="po/hello.pot", **kwargs)

    def create_po_link(self) -> Component:
        return self._create_component("po", "po-link/*.po")

    def create_po_mono(self, **kwargs) -> Component:
        return self._create_component(
            "po-mono", "po-mono/*.po", "po-mono/en.po", **kwargs
        )

    def create_srt(self) -> Component:
        return self._create_component("srt", "srt/*.srt", "srt/en.srt")

    def create_ts(self, suffix="", **kwargs) -> Component:
        return self._create_component("ts", f"ts{suffix}/*.ts", **kwargs)

    def create_ts_mono(self) -> Component:
        return self._create_component("ts", "ts-mono/*.ts", "ts-mono/en.ts")

    def create_iphone(self, **kwargs) -> Component:
        return self._create_component(
            "strings",
            "iphone/*.lproj/Localizable.strings",
            file_format_params={"strings_encoding": "utf-16"},
            **kwargs,
        )

    def create_android(self, suffix="", **kwargs) -> Component:
        return self._create_component(
            "aresource",
            f"android{suffix}/values-*/strings.xml",
            f"android{suffix}/values/strings.xml",
            **kwargs,
        )

    def create_json(self, **kwargs) -> Component:
        return self._create_component("json", "json/*.json", **kwargs)

    def create_json_mono(self, suffix="mono", **kwargs) -> Component:
        return self._create_component(
            "json", f"json-{suffix}/*.json", f"json-{suffix}/en.json", **kwargs
        )

    def create_json_webextension(self) -> Component:
        return self._create_component(
            "webextension",
            "webextension/_locales/*/messages.json",
            "webextension/_locales/en/messages.json",
        )

    def create_ftl(self, **kwargs) -> Component:
        return self._create_component(
            "fluent", "ftl/locales/*/test.ftl", "ftl/locales/en/test.ftl", **kwargs
        )

    def create_json_intermediate(self, **kwargs) -> Component:
        return self._create_component(
            "json",
            "intermediate/*.json",
            "intermediate/en.json",
            intermediate="intermediate/dev.json",
            **kwargs,
        )

    def create_json_intermediate_empty(self, **kwargs) -> Component:
        return self._create_component(
            "json",
            "intermediate/lang-*.json",
            "intermediate/lang-en.json",
            intermediate="intermediate/dev.json",
            **kwargs,
        )

    def create_joomla(self) -> Component:
        return self._create_component("joomla", "joomla/*.ini", "joomla/en-GB.ini")

    def create_ini(self) -> Component:
        return self._create_component("ini", "ini/*.ini", "ini/en.ini")

    def create_tsv(self) -> Component:
        return self._create_component("csv", "tsv/*.txt")

    def create_csv(self) -> Component:
        return self._create_component(
            "csv", "csv/*.txt", file_format_params={"csv_encoding": "auto"}
        )

    def create_csv_mono(self, **kwargs) -> Component:
        return self._create_component(
            "csv", "csv-mono/*.csv", "csv-mono/en.csv", **kwargs
        )

    def create_php_mono(self) -> Component:
        return self._create_component("php", "php-mono/*.php", "php-mono/en.php")

    def create_java(self, **kwargs) -> Component:
        return self._create_component(
            "properties",
            "java/swing_messages_*.properties",
            "java/swing_messages.properties",
            file_format_params={"properties_encoding": "iso-8859-1"},
            **kwargs,
        )

    def create_xliff(self, name="default", **kwargs) -> Component:
        return self._create_component("xliff", f"xliff/*/{name}.xlf", **kwargs)

    def create_xliff_mono(self, **kwargs) -> Component:
        return self._create_component(
            "xliff", "xliff-mono/*.xlf", "xliff-mono/en.xlf", **kwargs
        )

    def create_xliff_auto(self) -> Component:
        return self._create_component("xliff", "xliff-auto/*.xlf")

    def create_resx(self) -> Component:
        return self._create_component("resx", "resx/*.resx", "resx/en.resx")

    def create_yaml(self, **kwargs) -> Component:
        return self._create_component("yaml", "yml/*.yml", "yml/en.yml", **kwargs)

    def create_ruby_yaml(self) -> Component:
        return self._create_component("ruby-yaml", "ruby-yml/*.yml", "ruby-yml/en.yml")

    def create_dtd(self) -> Component:
        return self._create_component("dtd", "dtd/*.dtd", "dtd/en.dtd")

    def create_appstore(self, **kwargs) -> Component:
        return self._create_component(
            "appstore", "metadata/*", "metadata/en-US", **kwargs
        )

    def create_html(self) -> Component:
        return self._create_component(
            "html",
            "html/*.html",
            "html/en.html",
            edit_template=False,
            manage_units=False,
        )

    def create_idml(self) -> Component:
        return self._create_component(
            "idml",
            "idml/*.idml",
            "idml/en.idml",
            edit_template=False,
            manage_units=False,
        )

    def create_odt(self) -> Component:
        return self._create_component(
            "odf",
            "odt/*.odt",
            "odt/en.odt",
            edit_template=False,
            manage_units=False,
        )

    def create_winrc(self) -> Component:
        return self._create_component(
            "rc",
            "winrc/*.rc",
            "winrc/en-US.rc",
            edit_template=False,
            manage_units=False,
        )

    def create_tbx(self, **kwargs) -> Component:
        return self._create_component("tbx", "tbx/*.tbx", **kwargs)

    def create_link(self, **kwargs) -> Component:
        parent = self.create_iphone(*kwargs)
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            component = Component(
                name="Test2",
                slug="test2",
                project=parent.project,
                repo="weblate://test/test",
                file_format="po",
                filemask="po/*.po",
                new_lang="contact",
                **dict.fromkeys(INHERITABLE_COMPONENT_FLAGS, False),
            )
            with self.fixture_actor_context():
                component.save()
            return component

    def create_link_existing(
        self, name: str = "Test2", slug: str = "test2", **kwargs
    ) -> Component:
        component = self.component
        if "linked_children" in component.__dict__:
            del component.__dict__["linked_children"]
        params = {
            "project": self.project,
            "repo": component.get_repo_link_url(),
            "file_format": "po",
            "filemask": "po-duplicates/*.dpo",
            "new_lang": "contact",
            **dict.fromkeys(INHERITABLE_COMPONENT_FLAGS, False),
        }
        params.update(kwargs)
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            linked = Component(
                name=name,
                slug=slug,
                **params,
            )
            with self.fixture_actor_context():
                linked.save()
            return linked


class TempDirMixin:
    _tempdir: str | None = None

    @property
    def tempdir(self) -> str:
        if self._tempdir is None:
            msg = "tempdir not initialized"
            raise ValueError(msg)
        return self._tempdir

    def create_temp(self) -> None:
        self._tempdir = mkdtemp(suffix="weblate")

    def remove_temp(self) -> None:
        if self._tempdir:
            remove_tree(self._tempdir)
            self._tempdir = None


def create_test_billing(user: User, invoice: bool = True) -> Billing:
    plan = Plan.objects.create(
        limit_projects=1,
        display_limit_projects=1,
        name="Basic plan",
        price=19,
        yearly_price=199,
    )
    billing = Billing.objects.create(plan=plan)
    billing.workspace.add_owner(user)
    if invoice:
        Invoice.objects.create(
            billing=billing,
            amount=19,
            start=timezone.now() - timedelta(days=1),
            end=timezone.now() + timedelta(days=1),
        )
    return billing


class SocialCacheMixin:
    """
    Safely changes AUTHENTICATION_BACKENDS.

    Purge social_core authentication backends cache needs to be done upon any
    change to AUTHENTICATION_BACKENDS.
    """

    def enable(self) -> None:
        super().enable()
        social_core.backends.utils.BACKENDSCACHE = {}

    def disable(self) -> None:
        super().disable()
        social_core.backends.utils.BACKENDSCACHE = {}


# Lowercase name to be consistent with Django
# ruff: ignore[non-camel-case-class-name]
class social_core_override_settings(SocialCacheMixin, override_settings):
    pass


# Lowercase name to be consistent with Django
# ruff: ignore[non-camel-case-class-name]
class social_core_modify_settings(SocialCacheMixin, modify_settings):
    pass


# Lowercase name to be consistent with Django
# ruff: ignore[non-camel-case-class-name]
class enable_login_required_settings(override_settings):
    def __init__(self) -> None:
        middleware = settings.MIDDLEWARE.copy()
        middleware.insert(
            middleware.index("weblate.api.middleware.ThrottlingMiddleware"),
            "django.contrib.auth.middleware.LoginRequiredMiddleware",
        )
        self.options = {"MIDDLEWARE": middleware}
        super(override_settings, self).__init__()
