# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for translation views."""

from __future__ import annotations

import os
import shutil
import time
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse, urlsplit
from zipfile import ZipFile

from django.conf import settings
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import connection
from django.template.loader import render_to_string
from django.test.client import RequestFactory
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils.translation import activate
from openpyxl import load_workbook
from PIL import Image

from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
from weblate.auth.data import SELECTION_ALL
from weblate.auth.models import (
    Group,
    Permission,
    Role,
    TeamMembership,
    User,
    setup_project_groups,
)
from weblate.auth.permissions import _bind_upload_child_scope, _has_upload_child
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.models import (
    Category,
    Component,
    ComponentLink,
    ComponentList,
    Project,
    WorkflowSetting,
)
from weblate.trans.tests.test_models import RepoTestCase
from weblate.trans.tests.utils import (
    RepoTestMixin,
    clear_users_cache,
    create_another_user,
    create_test_user,
    fixup_languages_seq,
    wait_for_celery,
)
from weblate.trans.views.basic import add_languages_to_component
from weblate.utils.change_origin import acting_user_context
from weblate.utils.data import data_path
from weblate.utils.files import remove_tree
from weblate.utils.hash import hash_to_checksum
from weblate.utils.state import STATE_TRANSLATED
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.utils.views import zip_download
from weblate.utils.xml import parse_xml
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from django.test.client import Client as TestClient
    from django.test.client import _MonkeyPatchedWSGIResponse as TestClientResponse

    from weblate.trans.models import Translation, Unit
    from weblate.utils.state import StringState


class PaginatorTemplateTest(TestCase):
    def test_anchor_in_page_form_action(self) -> None:
        page_obj = Paginator(range(11), 10).page(1)

        rendered = render_to_string(
            "paginator.html", {"page_obj": page_obj, "anchor": "components"}
        )

        self.assertIn('<form method="get" action="#components">', rendered)


class ZipDownloadTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        # These direct helper calls have no request or database lifecycle to finish.
        self.enterContext(patch("django.http.response.signals.request_finished.send"))

    def test_content_disposition(self) -> None:
        test_cases = (
            ("translations", 'attachment; filename="translations.zip"'),
            (
                'quote"backslash\\',
                'attachment; filename="quote\\"backslash\\\\.zip"',
            ),
            (
                "čeština",
                "attachment; filename*=utf-8''%C4%8De%C5%A1tina.zip",
            ),
        )

        for name, expected in test_cases:
            with self.subTest(name=name):
                response = zip_download("", [], name=name)
                self.addCleanup(response.close)
                self.assertEqual(response["Content-Disposition"], expected)

    def test_zip_download_walks_empty_directories(self) -> None:
        with TemporaryDirectory() as root_name:
            root = Path(root_name)
            (root / "empty" / "nested").mkdir(parents=True)
            response = zip_download(str(root), [str(root)])
            self.addCleanup(response.close)

        with ZipFile(BytesIO(b"".join(response))) as archive:
            self.assertEqual(archive.namelist(), [])

    def test_zip_download_rejects_symlink_to_other_allowed_root(self) -> None:
        sentinel = b"other component"

        with TemporaryDirectory() as root_name:
            root = Path(root_name)
            component = root / "component"
            other_component = root / "other-component"
            component.mkdir()
            other_component.mkdir()
            (component / "regular.txt").write_bytes(b"inside component")
            (component / "shared.txt").write_bytes(b"shared translation")
            (other_component / "secret.txt").write_bytes(sentinel)
            os.symlink(component / "shared.txt", component / "safe_link.txt")
            os.symlink(other_component / "secret.txt", component / "cross_link.txt")

            response = zip_download(
                str(root),
                [str(component)],
                allowed_roots=[str(component), str(other_component)],
            )
            self.addCleanup(response.close)

        with ZipFile(BytesIO(b"".join(response)), "r") as archive:
            self.assertIn("component/regular.txt", archive.namelist())
            self.assertEqual(
                archive.read("component/safe_link.txt"), b"shared translation"
            )
            self.assertNotIn("component/cross_link.txt", archive.namelist())
            archived_files = [archive.read(name) for name in archive.namelist()]

        self.assertFalse(any(sentinel in content for content in archived_files))

    def test_zip_download_validates_symlinked_file(self) -> None:
        sentinel = b"outside repository"

        with TemporaryDirectory() as root_name, TemporaryDirectory() as outside_name:
            root = Path(root_name)
            outside = Path(outside_name)
            managed_metadata_files = {
                ".git/config": b"git metadata",
                ".hg/hgrc": b"mercurial metadata",
            }
            foreign_metadata_files = {
                ".svn/wc.db": b"subversion metadata",
                ".bzr/README": b"bazaar metadata",
                "CVS/Root": b"cvs metadata",
                "_darcs/patches": b"darcs metadata",
                "RCS/foo,v": b"rcs metadata",
                "SCCS/s.1": b"sccs metadata",
            }
            for filename, content in {
                **managed_metadata_files,
                **foreign_metadata_files,
            }.items():
                metadata = root / filename
                metadata.parent.mkdir()
                metadata.write_bytes(content)
            (root / "build").mkdir()
            (root / "build" / "translation.txt").write_bytes(b"build directory")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "translation.txt").write_bytes(
                b"node_modules directory"
            )
            (root / "regular.txt").write_bytes(b"inside repository")
            (root / "shared.txt").write_bytes(b"shared translation")
            (outside / "secret.txt").write_bytes(sentinel)
            os.symlink(root / "shared.txt", root / "safe_link.txt")
            os.symlink(root / ".svn" / "wc.db", root / "svn_metadata_link.db")
            os.symlink(root / "CVS" / "Root", root / "cvs_metadata_link")
            os.symlink(outside / "secret.txt", root / "leak_host.bin")
            os.symlink(root / "regular.txt", outside / "outside_link.txt")

            response = zip_download(
                str(root), [str(root), str(outside / "outside_link.txt")]
            )
            self.addCleanup(response.close)

        with ZipFile(BytesIO(b"".join(response)), "r") as archive:
            self.assertIn("regular.txt", archive.namelist())
            self.assertIn("build/translation.txt", archive.namelist())
            self.assertIn("node_modules/translation.txt", archive.namelist())
            self.assertEqual(archive.read("safe_link.txt"), b"shared translation")
            for filename in managed_metadata_files:
                with self.subTest(filename=filename):
                    self.assertNotIn(filename, archive.namelist())
            for filename in foreign_metadata_files:
                with self.subTest(filename=filename):
                    self.assertIn(filename, archive.namelist())
            self.assertIn("svn_metadata_link.db", archive.namelist())
            self.assertIn("cvs_metadata_link", archive.namelist())
            self.assertNotIn("leak_host.bin", archive.namelist())
            self.assertFalse(any(name.startswith("../") for name in archive.namelist()))
            archived_files = [archive.read(name) for name in archive.namelist()]

        self.assertFalse(any(sentinel in content for content in archived_files))

        with TemporaryDirectory() as root_name:
            root = Path(root_name)
            (root / ".SVN").mkdir()
            (root / ".SVN" / "entries").write_bytes(b"mixed case metadata")
            (root / "regular.txt").write_bytes(b"inside repository")
            response = zip_download(str(root), [str(root)])
            self.addCleanup(response.close)

        with ZipFile(BytesIO(b"".join(response)), "r") as archive:
            self.assertIn("regular.txt", archive.namelist())
            self.assertIn(".SVN/entries", archive.namelist())


class RegistrationTestMixin(TestCase):
    """Helper to share code for registration testing."""

    def assert_registration_mailbox(self, match: str | None = None) -> str:
        if match is None:
            match = "[Weblate] Your registration on Weblate"
        # Check mailbox
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, match)

        live_url = getattr(self, "live_server_url", None)

        # Parse URL
        url: str | None = None
        for line in mail.outbox[0].body.splitlines():
            if "verification_code" not in line:
                continue
            if "(" in line or ")" in line or "<" in line or ">" in line:
                continue
            if live_url and line.startswith(live_url):
                url = line
                break
            if line.startswith("http://example.com/"):
                url = line[18:]
                break

        self.assertIsNotNone(url, "Confirmation URL not found")
        return cast("str", url)

    def confirm_registration_url(
        self, url: str, client: TestClient | None = None, *, follow: bool = True
    ) -> TestClientResponse:
        client = client or self.client
        response = client.get(url, follow=follow)
        confirmation_template = "social_django/partial_pipeline_external_resume.html"
        if confirmation_template not in [
            template.name for template in response.templates
        ]:
            return response
        context = response.context
        return client.post(
            context["action_url"],
            {
                context["confirmation_parameter"]: context["confirmation_value"],
                context["confirmation_nonce_parameter"]: context["confirmation_nonce"],
            },
            follow=follow,
        )

    def assert_notify_mailbox(self, sent_mail) -> None:
        self.assertEqual(
            sent_mail.subject, "[Weblate] Activity on your account at Weblate"
        )

    def confirm_tos(
        self, user_client: TestClient, response: TestClientResponse
    ) -> TestClientResponse:
        url = response.redirect_chain[-1][0]
        parsed_url = urlparse(url)
        parsed_query = parse_qs(parsed_url.query)
        self.assertTrue(url.startswith(reverse("legal:confirm")))
        return user_client.post(
            url, {"confirm": "1", "next": parsed_query["next"]}, follow=True
        )


class ComponentTestCase(RepoTestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        clear_users_cache()
        super().setUpTestData()

    def setUp(self) -> None:
        super().setUp()
        # Many tests needs access to the request factory.
        self.factory = RequestFactory()
        self.set_up_component()
        # Invalidate caches
        cache.clear()

    def set_up_component(self) -> None:
        """Create the initial database state for a component test."""
        # Create user
        self.user = create_test_user()
        group = Group.objects.get(name="Users")
        self.user.groups.add(group)
        # Create project to have some test base
        self.component = self.create_component()
        self.project = self.component.project
        self.enterContext(acting_user_context(self.user))
        if not self.project.defined_groups.exists():
            setup_project_groups(self, self.project)
        self.translation = self.get_translation()

    @property
    def kw_project(self):
        return {"project": self.project.slug}

    @property
    def kw_project_path(self):
        return {"path": self.project.get_url_path()}

    @property
    def kw_component(self):
        return {"path": self.component.get_url_path()}

    @property
    def kw_translation(self):
        return {"path": self.translation.get_url_path()}

    @property
    def translation_url(self):
        return self.translation.get_absolute_url()

    @property
    def project_url(self):
        return self.project.get_absolute_url()

    @property
    def component_url(self):
        return self.component.get_absolute_url()

    def tearDown(self) -> None:
        super().tearDown()
        # Reset to English language
        activate("en")

    def update_fulltext_index(self) -> None:
        wait_for_celery()

    def make_manager(self) -> None:
        """Make user a Manager."""
        # Sitewide privileges
        self.user.groups.add(Group.objects.get(name="Managers"))
        # Project privileges
        self.project.add_user(self.user, "Administration")

    def set_up_authenticated_view(self) -> None:
        self.anotheruser = create_another_user()
        self.user.groups.add(Group.objects.get(name="Users"))
        self.client.login(username="testuser", password="testpassword")
        session = self.client.session
        session[SESSION_SENSITIVE_FACTOR_GRANT] = {
            "user": self.user.pk,
            "hash": self.user.get_session_auth_hash(),
            "time": int(time.time()),
        }
        session.save()

    def get_request(self, user=None):
        """Get fake request object."""
        request = self.factory.get("/")
        request.user = user or self.user
        request.session = "session"
        messages = FallbackStorage(request)
        # ruff: ignore[private-member-access]
        request._messages = messages
        return request

    def get_translation(self, language: str = "cs") -> Translation:
        return self.component.translation_set.get(language__code=language)

    def get_unit(
        self,
        source: str = "Hello, world!\n",
        language: str = "cs",
        translation: Translation | None = None,
    ) -> Unit:
        if translation is None:
            translation = self.get_translation(language)
        return translation.unit_set.get(source__startswith=source)

    def change_unit(
        self,
        target: str,
        source: str = "Hello, world!\n",
        language: str = "cs",
        translation: Translation | None = None,
        user: User | None = None,
        state: StringState = STATE_TRANSLATED,
    ) -> Unit:
        unit = self.get_unit(source, language, translation=translation)
        unit.translate(user or self.user, target, state)
        return unit

    def assert_redirects_offset(self, response, exp_path, exp_offset) -> None:
        """Assert that offset in response matches expected one."""
        self.assertEqual(response.status_code, 302)

        # We don't use all variables
        _scheme, _netloc, path, query, _fragment = urlsplit(response["Location"])

        self.assertEqual(path, exp_path)

        exp_offset = f"offset={exp_offset:d}"
        self.assertIn(exp_offset, query)

    def assert_png(self, response) -> None:
        """Check whether response contains valid PNG image."""
        # Check response status code
        self.assertEqual(response.status_code, 200)
        self.assert_png_data(response.content)

    def assert_png_data(self, content) -> None:
        """Check whether data is PNG image."""
        # Try to load PNG with PIL
        image = Image.open(BytesIO(content))
        self.assertEqual(image.format, "PNG")

    def assert_zip(self, response, filename: str | None = None):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        with ZipFile(BytesIO(b"".join(response)), "r") as zipfile:
            self.assertIsNone(zipfile.testzip())
            if filename is not None:
                self.assertIn(filename, zipfile.namelist())
                with zipfile.open(filename) as handle:
                    return handle.read()
            return None

    def assert_excel(self, response) -> None:
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            "; charset=utf-8",
        )
        load_workbook(BytesIO(response.content))

    def assert_svg(self, response) -> None:
        """Check whether response is a SVG image."""
        # Check response status code
        self.assertEqual(response.status_code, 200)
        tree = parse_xml(response.content)
        self.assertEqual(tree.tag, "{http://www.w3.org/2000/svg}svg")

    def assert_backend(
        self,
        expected_translated: int,
        language: str = "cs",
        translation: Translation | None = None,
    ) -> None:
        """Check that backend has correct data."""
        if translation is None:
            translation = self.get_translation(language)
        translation.commit_pending("test", None)
        store = translation.component.file_format_cls(
            translation.get_filename(),
            None,
            file_format_params=translation.component.file_format_params,
            file_validator=translation.component.check_file_is_valid,
        )
        messages: set[int] = set()
        translated = 0

        for unit in store.content_units:
            id_hash = unit.id_hash
            self.assertNotIn(id_hash, messages, "Duplicate string in the backend file!")
            if unit.is_translated():
                translated += 1

        self.assertEqual(
            translated,
            expected_translated,
            f"Did not find expected number of translations ({translated} != {expected_translated}).",
        )

    def edit_unit(
        self,
        source: str,
        target: str,
        language: str = "cs",
        follow: bool = False,
        translation: Translation | None = None,
        **kwargs,
    ):
        """Do edit single unit using web interface."""
        unit = self.get_unit(source, language, translation=translation)
        params = {
            "checksum": unit.checksum,
            "contentsum": hash_to_checksum(unit.content_hash),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "initial_state": str(unit.state),
            "target_0": target,
            "review": "20",
        }
        params.update(kwargs)
        return self.client.post(
            unit.translation.get_translate_url(), params, follow=follow
        )

    def log_as_jane(self) -> None:
        self.client.login(username="jane", password="testpassword")


class ViewTestCase(ComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.set_up_authenticated_view()


class ReusableComponentTestCase(ComponentTestCase):
    """Import once per class and restore repository files before every test."""

    _fixture_user_pk: int
    _fixture_component_pk: int
    _fixture_repo_paths: tuple[tuple[str, str], ...]
    _fixture_snapshot: tuple[tuple[Path, Path], ...]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        snapshot = Path(
            cls.enterClassContext(
                TemporaryDirectory(  # pylint: disable=consider-using-with
                    prefix="component-fixture-", dir=settings.DATA_DIR
                )
            )
        )
        builder = cls()
        cls.addClassCleanup(builder.doCleanups)
        cls.addClassCleanup(remove_tree, data_path("vcs"), True)
        RepoTestMixin.clone_test_repos(builder)
        # A failing factory must not leave configuration or lazy upstream
        # repositories changed for the next class. These paths may not exist
        # yet, and some factories access more than one VCS backend.
        with ExitStack() as construction_cleanup:
            for index, path in enumerate(
                (
                    data_path("home"),
                    data_path("test-repo.git"),
                    data_path("test-repo.hg"),
                    data_path("test-repo.svn"),
                )
            ):
                saved = snapshot / f"input-{index}" if path.exists() else None
                if saved is not None:
                    shutil.copytree(path, saved, symlinks=True)
                construction_cleanup.callback(
                    cls.restore_repositories, ((path, saved),)
                )
            cls.build_fixture(builder)
            cls._fixture_user_pk = builder.user.pk
            cls._fixture_component_pk = builder.component.pk
            # Keep only paths and primary keys; repository/parser objects can cache
            # state that database rollback and filesystem restoration do not reset.
            cls._fixture_repo_paths = tuple(
                (key, builder.__dict__[key])
                for key in (
                    "git_repo_path",
                    "mercurial_repo_path",
                    "subversion_repo_path",
                )
                if key in builder.__dict__
            )
            paths = [data_path("vcs"), data_path("home")]
            paths.extend(Path(path) for _, path in cls._fixture_repo_paths)
            cls._fixture_snapshot = tuple(
                (path, snapshot / str(index)) for index, path in enumerate(paths)
            )
            for path, saved in cls._fixture_snapshot:
                shutil.copytree(path, saved, symlinks=True)
            cls.addClassCleanup(cls.restore_repositories, cls._fixture_snapshot)
            construction_cleanup.pop_all()

    @classmethod
    def build_fixture(cls, builder: ComponentTestCase) -> None:
        """Construct shared data using the subclass's component factory."""
        ComponentTestCase.set_up_component(builder)

    @staticmethod
    def restore_repositories(
        snapshot: tuple[tuple[Path, Path | None], ...],
    ) -> None:
        """Restore mutable files, including after the final test fails."""
        for path, saved in snapshot:
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                remove_tree(path, True)
            if saved is not None:
                shutil.copytree(saved, path, symlinks=True)

    def clone_test_repos(self) -> None:
        super().clone_test_repos()
        self.restore_repositories(self._fixture_snapshot)
        # Reuse restored upstream repositories instead of copying the base
        # archive again when a test accesses one of the lazy path properties.
        self.__dict__.update(self._fixture_repo_paths)

    def set_up_component(self) -> None:
        Language.objects.flush_object_cache()
        clear_users_cache()
        cache.clear()
        self.user = User.objects.get(pk=self._fixture_user_pk)
        self.component = Component.objects.get(pk=self._fixture_component_pk)
        self.project = self.component.project
        self.enterContext(acting_user_context(self.user))
        self.translation = self.get_translation()


class ReusableViewTestCase(ReusableComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.set_up_authenticated_view()


class FixtureComponentTestCase(ComponentTestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        """Manually load fixture."""
        # The fixture load resets the sequences, which survive the class rollback.
        # Realign them with the original rows after Django restores those rows.
        cls.addClassCleanup(fixup_languages_seq)

        # Ensure there are no Language objects, we add
        # them in defined order in fixture
        Language.objects.all().delete()

        # Stolen from setUpClass, we just need to do it
        # after transaction checkpoint and deleting languages
        for db_name in cls._databases_names(include_mirrors=False):
            call_command(
                "loaddata", "simple-project.json", verbosity=0, database=db_name
            )
        # Apply group project/language automation
        for group in Group.objects.iterator():
            group.save()

        # Make sure anonymous cache is cleared
        clear_users_cache()

        super().setUpTestData()

    def clone_test_repos(self) -> None:
        return

    # pylint: disable=arguments-differ
    def create_project(self, name: str = "Test", slug: str = "test", **kwargs):
        project = Project.objects.all()[0]
        self.enterContext(acting_user_context(self.user))
        setup_project_groups(self, project)
        return project

    def create_component(self):
        component = self.create_project().component_set.all()[0]
        self.enterContext(acting_user_context(self.user))
        component.create_path()
        return component


class FixtureTestCase(FixtureComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.set_up_authenticated_view()


class TranslationManipulationTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.component.new_lang = "add"
        self.component.save()

    def create_component(self):
        return self.create_po_new_base()

    def test_model_add(self) -> None:
        self.assertTrue(
            self.component.add_new_language(
                Language.objects.get(code="af"), self.get_request()
            )
        )
        self.assertTrue(
            self.component.translation_set.filter(language_code="af").exists()
        )

    def test_existing_language_policy(self) -> None:
        self.component.new_lang = "existing"
        self.component.inherit_new_lang = False
        self.component.save()
        language = Language.objects.get(code="af")
        request = self.get_request()
        self.assertIsNone(self.component.add_new_language(language, request))
        source = self.create_po_new_base(name="other", project=self.project)
        self.assertIsNotNone(source.add_new_language(language, None))
        self.assertIsNotNone(self.component.add_new_language(language, request))

    def test_existing_language_request(self) -> None:
        self.project.new_lang = "existing"
        self.project.inherit_new_lang = False
        self.project.save()
        self.component.inherit_new_lang = True
        self.component.save()
        url = reverse("new-language", kwargs={"path": self.component.get_url_path()})
        response = self.client.get(url)
        self.assertContains(response, "Other languages are requested")
        response = self.client.post(url, {"lang": "af"}, follow=True)
        self.assertIn(
            "A request for a new translation has been sent to the project's maintainers.",
            [message.message for message in response.context["messages"]],
        )
        self.assertFalse(
            self.component.translation_set.filter(language_code="af").exists()
        )
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.REQUESTED_LANGUAGE
            ).exists()
        )

    def test_existing_language_mixed_submission_change_references(self) -> None:
        self.component.new_lang = "existing"
        self.component.inherit_new_lang = False
        self.component.save()
        existing_language = Language.objects.get(code="af")
        requested_language = Language.objects.get(code="fa")
        source = self.create_po_new_base(name="other", project=self.project)
        source.add_new_language(existing_language, None)

        group = Group.objects.create(
            name="Multiple languages", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        role = Role.objects.create(name="Multiple languages")
        role.permissions.add(Permission.objects.get(codename="translation.add_more"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("translation.add_more", self.component))
        self.assertFalse(self.user.has_perm("component.edit", self.component))

        _, counts = add_languages_to_component(
            self.get_request(),
            self.user,
            [existing_language, requested_language],
            self.component,
            show_messages=False,
        )
        self.assertEqual(counts["added_af"], 1)
        self.assertEqual(counts["requested_fa"], 1)
        created = self.component.translation_set.get(language=existing_language)
        added = self.component.change_set.get(action=ActionEvents.ADDED_LANGUAGE)
        self.assertEqual(added.translation, created)
        self.assertEqual(added.language, existing_language)
        self.assertEqual(added.details["language"], "af")
        requested = self.component.change_set.get(
            action=ActionEvents.REQUESTED_LANGUAGE
        )
        self.assertIsNone(requested.translation_id)
        self.assertIsNone(requested.language_id)
        self.assertEqual(requested.component, self.component)
        self.assertEqual(requested.details["language"], "fa")
        self.assertEqual(
            requested.get_absolute_url(), self.component.get_absolute_url()
        )
        self.assertFalse(
            self.component.translation_set.filter(language=requested_language).exists()
        )

    def test_existing_language_shared_membership(self) -> None:
        self.component.new_lang = "existing"
        self.component.inherit_new_lang = False
        self.component.save()
        owner = self.create_project(name="Owner", slug="owner")
        shared = self.create_po_new_base(name="shared", project=owner)
        language = Language.objects.get(code="af")
        shared.add_new_language(language, None)
        ComponentLink.objects.create(component=shared, project=self.project)

        self.assertIn(language.pk, self.project.get_existing_target_language_ids())
        self.assertNotIn(
            shared.source_language_id, self.project.get_existing_target_language_ids()
        )
        shared.is_glossary = True
        shared.save(update_fields=["is_glossary"])
        self.assertNotIn(language.pk, self.project.get_existing_target_language_ids())
        shared.is_glossary = False
        shared.save(update_fields=["is_glossary"])
        self.assertIsNotNone(
            self.component.add_new_language(language, self.get_request())
        )

    def test_language_addition_requires_component_permission(self) -> None:
        owner = self.create_project(name="Owner", slug="owner")
        shared = self.create_po_new_base(name="shared", project=owner, new_lang="add")
        ComponentLink.objects.create(component=shared, project=self.project)
        self.user.groups.clear()
        group = Group.objects.create(
            name="Local languages", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        role = Role.objects.create(name="Local languages")
        role.permissions.add(Permission.objects.get(codename="translation.add"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("translation.add", self.project))
        self.assertFalse(self.user.has_perm("translation.add", shared))
        language = Language.objects.get(code="af")
        with patch.object(shared, "commit_pending") as commit_pending:
            _, counts = add_languages_to_component(
                self.get_request(), self.user, [language], shared, show_messages=False
            )
        commit_pending.assert_not_called()
        self.assertEqual(counts["errors_af"], 1)
        self.assertFalse(shared.translation_set.filter(language=language).exists())
        self.assertFalse(
            shared.change_set.filter(
                action__in=[
                    ActionEvents.ADDED_LANGUAGE,
                    ActionEvents.REQUESTED_LANGUAGE,
                ]
            ).exists()
        )

    def test_existing_language_membership(self) -> None:
        language = Language.objects.get(code="af")
        self.assertNotIn(
            self.component.source_language_id,
            self.project.get_existing_target_language_ids(),
        )
        source = self.create_po_new_base(name="other", project=self.project)
        translation = source.add_new_language(language, None)
        assert translation is not None
        self.assertIn(language.pk, self.project.get_existing_target_language_ids())
        category = Category.objects.create(
            name="Other category", slug="other-category", project=self.project
        )
        Component.objects.filter(pk=source.pk).update(category=category)
        self.assertIn(language.pk, self.project.get_existing_target_language_ids())
        other_project = self.create_project(name="Other", slug="other")
        Component.objects.filter(pk=source.pk).update(
            project=other_project, category=None
        )
        self.assertNotIn(language.pk, self.project.get_existing_target_language_ids())
        Component.objects.filter(pk=source.pk).update(project=self.project)
        source.is_glossary = True
        source.save(update_fields=["is_glossary"])
        self.assertNotIn(language.pk, self.project.get_existing_target_language_ids())
        source.is_glossary = False
        source.save(update_fields=["is_glossary"])
        translation.delete()
        self.assertNotIn(language.pk, self.project.get_existing_target_language_ids())

    def test_existing_language_privileged_creation(self) -> None:
        self.component.new_lang = "existing"
        self.component.inherit_new_lang = False
        self.component.save()
        self.user.is_superuser = True
        self.user.save()
        self.assertIsNotNone(
            self.component.add_new_language(
                Language.objects.get(code="af"), self.get_request()
            )
        )
        self.assertIsNotNone(
            self.component.add_new_language(Language.objects.get(code="fa"), None)
        )

    def test_existing_language_snapshot_cannot_be_replaced_by_live_membership(
        self,
    ) -> None:
        self.component.new_lang = "existing"
        self.component.inherit_new_lang = False
        self.component.save()
        snapshot = self.project.get_existing_target_language_ids()
        language = Language.objects.get(code="af")
        source = self.create_po_new_base(name="other", project=self.project)
        source.add_new_language(language, None)
        self.assertIsNone(
            self.component.add_new_language(
                language, self.get_request(), existing_language_ids=snapshot
            )
        )
        self.assertFalse(
            self.component.translation_set.filter(language=language).exists()
        )

    def test_model_add_duplicate(self) -> None:
        request = self.get_request()
        self.assertFalse(get_messages(request))
        self.assertIsNone(
            self.component.add_new_language(Language.objects.get(code="de"), request)
        )
        self.assertTrue(get_messages(request))

    def test_model_add_disabled(self) -> None:
        self.component.new_lang = "contact"
        self.component.save()
        self.assertFalse(
            self.component.add_new_language(
                Language.objects.get(code="af"), self.get_request()
            )
        )

    def test_model_add_superuser(self) -> None:
        self.component.new_lang = "contact"
        self.component.save()
        self.user.is_superuser = True
        self.user.save()
        self.assertTrue(
            self.component.add_new_language(
                Language.objects.get(code="af"), self.get_request()
            )
        )

    def test_remove(self) -> None:
        translation = self.component.translation_set.get(language_code="de")
        translation.remove(self.user)
        # Force scanning of the repository
        self.component.create_translations_immediate()
        self.assertFalse(
            self.component.translation_set.filter(language_code="de").exists()
        )


class ProjectLanguageAdditionTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        # default test component is new_lang = "contact"
        self.components = {"contact": self.component}
        for new_lang in ["add", "none", "url"]:
            self.components[new_lang] = self.create_po_new_base(
                new_lang=new_lang,
                name=f"test-{new_lang}",
                project=self.project,
            )
        self.url = reverse("new-language", kwargs={"path": self.project.get_url_path()})
        self.obj = self.project

    def create_component(self):
        return self.create_po_new_base()

    def test_no_eligible_components(self) -> None:
        self.obj.component_set.update(new_lang="none")
        response = self.client.get(self.url, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())
        self.assertContains(
            response, "Language addition is not supported by any of the components."
        )

        response = self.client.get(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())
        self.assertContains(
            response, "Language addition is not supported by any of the components."
        )

        self.user.is_superuser = True
        self.user.save()

        response = self.client.get(self.url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response, "Language addition is not supported by any of the components."
        )
        self.assertIn("form", response.context)

    def test_permission(self) -> None:
        self.project.access_control = Project.ACCESS_PROTECTED
        self.project.save(update_fields=["access_control"])
        response = self.client.get(self.url, follow=True)
        self.assertEqual(response.status_code, 403)

    def test_existing_language_excluded(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        for component in self.components.values():
            self.client.post(
                reverse("new-language", kwargs={"path": component.get_url_path()}),
                {"lang": "af"},
                follow=True,
            )
            self.assertTrue(
                component.translation_set.filter(language_code="af").exists()
            )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("form", response.context)
        codes = {c[0] for c in response.context["form"]["lang"].field.choices}
        self.assertNotIn("af", codes)

        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertEqual(response.status_code, 200)
        messages = [m.message for m in response.context["messages"]]
        self.assertCountEqual(
            messages,
            [
                "Please fix errors in the form.",
            ],
        )

    def test_bulk_language_addition_excludes_shared_components(self) -> None:
        owner = self.create_project(name="Owner", slug="owner")
        shared = self.create_po_new_base(
            name="shared", project=owner, new_lang="existing", inherit_new_lang=False
        )
        ComponentLink.objects.create(
            component=shared,
            project=self.project,
            category=self.obj if isinstance(self.obj, Category) else None,
        )
        language = Language.objects.get(code="af")
        self.component.add_new_language(language, None)
        self.user.groups.clear()
        group = Group.objects.create(
            name="Local languages", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        role = Role.objects.create(name="Local languages")
        role.permissions.add(Permission.objects.get(codename="translation.add"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("translation.add", self.project))
        self.assertFalse(self.user.has_perm("translation.add", shared))

        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())
        self.assertTrue(
            self.components["add"].translation_set.filter(language=language).exists()
        )
        self.assertFalse(shared.translation_set.filter(language=language).exists())
        self.assertFalse(
            shared.change_set.filter(
                action__in=[
                    ActionEvents.ADDED_LANGUAGE,
                    ActionEvents.REQUESTED_LANGUAGE,
                ]
            ).exists()
        )
        # Bulk operations exclude shared components even for their administrators.
        self.user.is_superuser = True
        self.user.save()
        self.user.clear_permissions_cache()
        self.assertNotIn(
            shared, self.obj.components_user_can_add_new_language(self.user)
        )

    def test_existing_language_bulk_snapshot(self) -> None:
        component = self.components["contact"]
        component.new_lang = "existing"
        component.inherit_new_lang = False
        component.save()
        # Force unrestricted creation first, to exercise the snapshot.
        with patch.object(
            type(self.obj),
            "components_user_can_add_new_language",
            return_value=Component.objects.filter(
                pk__in=[self.components["add"].pk, component.pk]
            ).order_by("-pk"),
        ):
            response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            self.components["add"].translation_set.filter(language_code="af").exists()
        )
        self.assertFalse(component.translation_set.filter(language_code="af").exists())
        self.assertTrue(
            component.change_set.filter(action=ActionEvents.REQUESTED_LANGUAGE).exists()
        )

    def test_view_add_language(self) -> None:
        self.assertTrue(
            all(
                not c.translation_set.filter(language_code="af").exists()
                for c in self.components.values()
            )
        )
        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())

        messages = [m.message for m in response.context["messages"]]
        self.assertCountEqual(
            messages,
            [
                "Language Afrikaans added to 1 component.",
                "Language Afrikaans requested for 1 component.",
            ],
        )
        for new_lang, component in self.components.items():
            lang_exists = component.translation_set.filter(language_code="af").exists()
            self.assertEqual(lang_exists, new_lang == "add")

    def test_view_add_duplicate_language(self) -> None:
        """Test adding a language that already exists in some components."""
        # Add the language to one component directly
        self.assertTrue(
            all(
                not c.translation_set.filter(language_code="af").exists()
                for c in self.components.values()
            )
        )

        self.user.is_superuser = True
        self.user.save()
        self.assertTrue(
            self.components["contact"].add_new_language(
                Language.objects.get(code="af"), self.get_request()
            )
        )
        self.assertTrue(
            self.components["add"].add_new_language(
                Language.objects.get(code="pa"), self.get_request()
            )
        )
        self.user.is_superuser = False
        self.user.save()

        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())

        messages = [m.message for m in response.context["messages"]]
        self.assertCountEqual(
            messages,
            [
                "Language Afrikaans added to 1 component.",
            ],
        )

        response = self.client.post(self.url, {"lang": "pa"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())
        messages = [m.message for m in response.context["messages"]]
        self.assertCountEqual(
            messages,
            [
                "Language Punjabi requested for 1 component.",
                "Language Punjabi could not be added to 1 component. Please check the component's configuration.",
            ],
        )

    def test_view_add_language_superuser(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        self.assertTrue(
            all(
                not c.translation_set.filter(language_code="af").exists()
                for c in self.components.values()
            )
        )
        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())

        messages = [m.message for m in response.context["messages"]]
        self.assertCountEqual(
            messages,
            [
                "Language Afrikaans added to 4 components.",
            ],
        )

        for component in self.components.values():
            self.assertTrue(
                component.translation_set.filter(language_code="af").exists()
            )

    def test_category_override_new_lang_policy(self) -> None:
        self.project.new_lang = "none"
        self.project.save(update_fields=["new_lang"])
        category = Category.objects.create(
            name="Add category",
            slug="add-category",
            project=self.project,
            new_lang="add",
            inherit_new_lang=False,
        )
        component = self.create_po_new_base(
            new_lang="none",
            name="test-inherited-add",
            project=self.project,
        )
        component.category = category
        component.inherit_new_lang = True
        component.save(update_fields=["category", "inherit_new_lang"])

        eligible_ids = set(
            self.project.components_user_can_add_new_language(self.user).values_list(
                "pk", flat=True
            )
        )

        self.assertIn(component.pk, eligible_ids)

    def test_category_blocks_inherited_new_lang_policy(self) -> None:
        category = Category.objects.create(
            name="Disabled category",
            slug="disabled-category",
            project=self.project,
            new_lang="none",
            inherit_new_lang=False,
        )
        component = self.create_po_new_base(
            new_lang="add",
            name="test-inherited-none",
            project=self.project,
        )
        component.category = category
        component.inherit_new_lang = True
        component.save(update_fields=["category", "inherit_new_lang"])

        eligible_ids = set(
            self.project.components_user_can_add_new_language(self.user).values_list(
                "pk", flat=True
            )
        )

        self.assertNotIn(component.pk, eligible_ids)

    def test_shared_component_uses_own_inherited_new_lang_policy(self) -> None:
        project = self.create_project(name="Shared source", slug="shared-source")
        project.new_lang = "none"
        project.save(update_fields=["new_lang"])
        component = self.create_po_new_base(
            new_lang="add",
            name="test-shared-inherited-none",
            project=project,
        )
        component.inherit_new_lang = True
        component.save(update_fields=["inherit_new_lang"])
        component.links.add(self.project)

        eligible_ids = set(
            self.project.components_user_can_add_new_language(self.user).values_list(
                "pk", flat=True
            )
        )

        self.assertNotIn(component.pk, eligible_ids)


class CategoryLanguageAdditionTest(ProjectLanguageAdditionTest):
    def setUp(self) -> None:
        super().setUp()
        self.category = self.create_category(self.project)

        for component in self.components.values():
            component.category = self.category
            component.save(update_fields=["category"])

        self.url = reverse(
            "new-language", kwargs={"path": self.category.get_url_path()}
        )
        self.obj = self.category

    def test_category_add_no_extra_components(self) -> None:
        """Test that adding a language to a category does not add it to components not in the category."""
        # Create a component in the same project but outside the category
        outside_component = self.create_po_new_base(
            new_lang="add",
            name="test-outside",
            project=self.project,
        )
        self.assertIsNone(outside_component.category)

        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.obj.get_absolute_url())

        for component in self.components.values():
            self.assertTrue(
                component.translation_set.filter(language_code="af").exists()
            )

        # Language should NOT have been added to the component outside the category
        self.assertFalse(
            outside_component.translation_set.filter(language_code="af").exists()
        )

    def test_child_category_override_new_lang_policy(self) -> None:
        self.category.new_lang = "none"
        self.category.inherit_new_lang = False
        self.category.save(update_fields=["new_lang", "inherit_new_lang"])
        child = Category.objects.create(
            name="Child add category",
            slug="child-add-category",
            project=self.project,
            category=self.category,
            new_lang="add",
            inherit_new_lang=False,
        )
        component = self.create_po_new_base(
            new_lang="none",
            name="test-child-inherited-add",
            project=self.project,
        )
        component.category = child
        component.inherit_new_lang = True
        component.save(update_fields=["category", "inherit_new_lang"])

        eligible_ids = set(
            self.category.components_user_can_add_new_language(self.user).values_list(
                "pk", flat=True
            )
        )

        self.assertIn(component.pk, eligible_ids)

    def test_child_category_blocks_inherited_new_lang_policy(self) -> None:
        self.category.new_lang = "add"
        self.category.inherit_new_lang = False
        self.category.save(update_fields=["new_lang", "inherit_new_lang"])
        child = Category.objects.create(
            name="Child disabled category",
            slug="child-disabled-category",
            project=self.project,
            category=self.category,
            new_lang="none",
            inherit_new_lang=False,
        )
        component = self.create_po_new_base(
            new_lang="add",
            name="test-child-inherited-none",
            project=self.project,
        )
        component.category = child
        component.inherit_new_lang = True
        component.save(update_fields=["category", "inherit_new_lang"])

        eligible_ids = set(
            self.category.components_user_can_add_new_language(self.user).values_list(
                "pk", flat=True
            )
        )

        self.assertNotIn(component.pk, eligible_ids)


class GlossaryProjectLanguageAdditionTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.glossary_project = self.create_project(
            name="Glossaries", slug="glossaries"
        )
        self.glossary = self.glossary_project.scratch_create_component(
            "Glossary",
            "glossary",
            Language.objects.get(code="en"),
            "tbx",
            is_glossary=True,
            acting_user=self.user,
        )
        self.url = reverse(
            "new-language", kwargs={"path": self.glossary_project.get_url_path()}
        )

    def test_administrator_can_add_language(self) -> None:
        setup_project_groups(self, self.glossary_project)
        self.glossary_project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("project.edit", self.glossary_project))
        shared_glossary = self.project.scratch_create_component(
            "Shared glossary",
            "shared-glossary",
            self.glossary.source_language,
            "tbx",
            is_glossary=True,
            acting_user=self.user,
        )
        shared_glossary.links.add(self.glossary_project)
        self.assertNotIn(
            shared_glossary,
            self.glossary_project.components_user_can_add_new_language(self.user),
        )

        response = self.client.get(self.glossary_project.get_absolute_url())
        self.assertRegex(
            response.content.decode(), rf'id="list-add-button"\s+href="{self.url}"'
        )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        choices = {
            code for code, _label in response.context["form"].fields["lang"].choices
        }
        self.assertIn("af", choices)
        self.assertNotIn("en", choices)

        response = self.client.post(self.url, {"lang": "af"})
        self.assertRedirects(response, self.glossary_project.get_absolute_url())
        translation = self.glossary.translation_set.get(language_code="af")
        change = self.glossary.change_set.get(action=ActionEvents.ADDED_LANGUAGE)
        self.assertEqual(change.translation, translation)
        self.assertEqual(change.user, self.user)
        self.assertFalse(
            shared_glossary.translation_set.filter(language_code="af").exists()
        )

    def test_translator_cannot_add_language_with_default_policy(self) -> None:
        self.assertTrue(self.user.has_perm("translation.add", self.glossary_project))
        self.assertFalse(self.user.has_perm("project.edit", self.glossary_project))
        self.assertEqual(self.glossary.effective_new_lang, "none")

        response = self.client.get(self.glossary_project.get_absolute_url())
        self.assertNotContains(response, f'href="{self.url}"')

        response = self.client.post(self.url, {"lang": "af"}, follow=True)
        self.assertRedirects(response, self.glossary_project.get_absolute_url())
        self.assertContains(
            response, "Language addition is not supported by any of the components."
        )
        self.assertFalse(
            self.glossary.translation_set.filter(language_code="af").exists()
        )

    def test_restricted_regular_component_in_category_excludes_glossaries(self) -> None:
        self.glossary.new_lang = "add"
        self.glossary.save(update_fields=["new_lang"])
        self.assertIn(
            self.glossary,
            self.glossary_project.components_user_can_add_new_language(self.user),
        )
        category = self.create_category(self.glossary_project)
        regular = self.create_po_new_base(
            name="Regular",
            project=self.glossary_project,
            category=category,
            restricted=True,
            new_lang="none",
            inherit_new_lang=False,
        )

        self.user.clear_permissions_cache()
        self.assertNotIn(
            regular, self.glossary_project.get_child_components_access(self.user)
        )
        self.assertFalse(
            self.glossary_project.components_user_can_add_new_language(
                self.user
            ).exists()
        )


class LanguageOverviewTest(ReusableViewTestCase):
    def test_component_hierarchy(self) -> None:
        parent = self.create_category(self.project)
        child = Category.objects.create(
            project=self.project, category=parent, name="Nested", slug="nested"
        )
        parent_component = self.create_po(
            project=self.project, category=parent, name="Parent component"
        )
        child_component = self.create_po(
            project=self.project, category=child, name="Child component"
        )
        self.create_po(
            project=self.project,
            category=child,
            name="Restricted child component",
            restricted=True,
        )
        source = self.create_project(name="Shared source", slug="shared-source")
        other = self.create_project(name="Other destination", slug="other-destination")
        shared = self.create_po(project=source, name="Shared component")
        ComponentLink.objects.create(
            component=shared, project=self.project, category=child
        )
        ComponentLink.objects.create(component=shared, project=other)
        root_shared = self.create_po(project=source, name="Root shared component")
        ComponentLink.objects.create(component=root_shared, project=self.project)

        language = self.translation.language
        project_language = ProjectLanguage(self.project, language)
        parent_language = CategoryLanguage(parent, language)
        child_language = CategoryLanguage(child, language)
        pages = (
            (project_language, (self.component, root_shared), (parent_language,)),
            (parent_language, (parent_component,), (child_language,)),
            (child_language, (child_component, shared), ()),
        )
        for locale in ("en", "pl"):
            self.user.profile.language = locale
            self.user.profile.save(update_fields=["language"])
            for scope, components, categories in pages:
                with self.subTest(locale=locale, url=scope.get_absolute_url()):
                    response = self.client.get(scope.get_absolute_url())
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.wsgi_request.LANGUAGE_CODE, locale)
                    self.assertCountEqual(
                        [row.component_id for row in response.context["translations"]],
                        [component.pk for component in components],
                    )
                    self.assertEqual(
                        [
                            item.get_absolute_url()
                            for item in response.context["categories"]
                        ],
                        [item.get_absolute_url() for item in categories],
                    )
                    for category in categories:
                        self.assertContains(response, category.get_absolute_url())
                    if categories:
                        self.assertGreater(
                            response.context["language_stats"].all,
                            sum(
                                row.stats.all
                                for row in response.context["translations"]
                            ),
                        )

        for page, component in enumerate((root_shared, self.component), start=1):
            with (
                self.subTest(page=page),
                patch("weblate.utils.views.get_page_limit", return_value=(page, 1)),
            ):
                response = self.client.get(
                    project_language.get_absolute_url(), {"sort_by": "name"}
                )
                self.assertEqual(response.status_code, 200)
                listing = response.context["translations"]
                self.assertEqual(listing.paginator.count, 2)
                self.assertEqual(listing.number, page)
                self.assertEqual([row.component_id for row in listing], [component.pk])

    def test_missing_translations_use_component_hierarchy(self) -> None:
        category = self.create_category(self.project)
        root = self.create_po_new_base(
            project=self.project, name="Root component", new_lang="add"
        )
        source = self.create_project(name="Shared source", slug="shared-source")
        shared = self.create_po_new_base(
            project=source, name="Shared component", new_lang="add"
        )
        ComponentLink.objects.create(
            component=shared, project=self.project, category=category
        )
        language = Language.objects.get(code="pl")
        for scope, component in (
            (ProjectLanguage(self.project, language), root),
            (CategoryLanguage(category, language), shared),
        ):
            with self.subTest(url=scope.get_absolute_url()):
                response = self.client.get(scope.get_absolute_url())
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [
                        row.component.pk
                        for row in response.context["translation_objects"]
                        if getattr(row, "is_ghost", False)
                    ],
                    [component.pk],
                )
                create_url = reverse(
                    "new-language", kwargs={"path": component.get_url_path()}
                )
                self.assertContains(response, f'action="{create_url}"')

    def test_shared_root_translation_creation_uses_owner_policy(self) -> None:
        source = self.create_project(
            name="Shared source",
            slug="shared-source",
            new_lang="none",
            inherit_new_lang=False,
        )
        shared = self.create_po_new_base(
            project=source, name="Shared component", inherit_new_lang=True
        )
        ComponentLink.objects.create(component=shared, project=self.project)
        language = Language.objects.get(code="pl")
        url = ProjectLanguage(self.project, language).get_absolute_url()
        create_url = reverse("new-language", kwargs={"path": shared.get_url_path()})

        self.project.new_lang = "add"
        self.project.inherit_new_lang = False
        self.project.save(update_fields=["new_lang", "inherit_new_lang"])
        self.assertNotContains(self.client.get(url), shared.name, status_code=200)

        self.project.new_lang = "none"
        self.project.save(update_fields=["new_lang"])
        source.new_lang = "add"
        source.save(update_fields=["new_lang"])
        self.assertContains(self.client.get(url), f'action="{create_url}"')

        response = self.client.post(create_url, {"lang": language.code})
        translation = shared.translation_set.get(language=language)
        self.assertRedirects(response, translation.get_absolute_url())

    @override_settings(HIDE_SHARED_GLOSSARY_COMPONENTS=True)
    def test_project_language_hides_shared_glossary(self) -> None:
        source = self.create_project(name="Shared source", slug="shared-source")
        language = self.component.source_language
        glossary = source.scratch_create_component(
            "Shared glossary",
            "shared-glossary",
            language,
            "tbx",
            is_glossary=True,
            acting_user=self.user,
        )
        ComponentLink.objects.create(component=glossary, project=self.project)
        self.assertTrue(glossary.translation_set.filter(language=language).exists())
        url = ProjectLanguage(self.project, language).get_absolute_url()

        response = self.client.get(url)
        self.assertNotContains(response, glossary.name, status_code=200)

        with override_settings(HIDE_SHARED_GLOSSARY_COMPONENTS=False):
            response = self.client.get(url)
        self.assertContains(response, glossary.name, status_code=200)


class BasicViewTest(ReusableViewTestCase):
    def assert_upload_placeholder(self, response, tab: str) -> None:
        self.assertContains(response, "Upload translation")
        self.assertContains(response, 'data-bs-target="#upload"', count=1)
        self.assertContains(response, 'id="upload"', count=1)
        self.assertContains(
            response, "Uploading translations at this level is not supported."
        )
        self.assertContains(response, f'data-bs-target="{tab}"')

    def assert_no_upload_placeholder(self, response) -> None:
        self.assertNotContains(response, "Upload translation")
        self.assertNotContains(response, 'data-bs-target="#upload"')
        self.assertNotContains(response, 'id="upload"')

    def test_view_project(self) -> None:
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, "test/test")
        self.assertNotContains(response, "Spanish")

    def test_view_project_listing_columns(self) -> None:
        # Default columns
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, "Unfinished words")
        self.assertNotContains(response, "Total strings")

        # Customized columns
        self.user.profile.listing_columns = ["total", "checks"]
        self.user.profile.save(update_fields=["listing_columns"])
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, "Total strings")
        self.assertNotContains(response, "Unfinished words")

    def test_view_project_upload_placeholder(self) -> None:
        response = self.client.get(self.project.get_absolute_url())

        self.assert_upload_placeholder(response, "#languages")

    def test_upload_placeholder_for_membership_limited_translator(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])

        self.user.groups.clear()
        group = Group.objects.create(
            name="Limited upload", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        group.roles.add(Role.objects.get(name="Power user"))
        self.user.groups.add(group)
        membership = TeamMembership.objects.get(user=self.user, group=group)
        membership.limit_languages.set([self.translation.language])
        self.user.clear_permissions_cache()

        for url, tab in (
            (self.project.get_absolute_url(), "#languages"),
            (self.component.get_absolute_url(), "#translations"),
            (category.get_absolute_url(), "#languages"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assert_upload_placeholder(response, tab)

    def test_upload_placeholder_skips_children_without_upload_scope(self) -> None:
        self.user.groups.clear()
        group = Group.objects.create(
            name="Project access only", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        with patch(
            "weblate.auth.permissions._get_upload_child_translations"
        ) as get_upload_child_translations:
            response = self.client.get(self.project.get_absolute_url())

        self.assert_no_upload_placeholder(response)
        get_upload_child_translations.assert_not_called()

    def test_upload_placeholder_skips_children_for_anonymous_user(self) -> None:
        self.client.logout()
        with patch(
            "weblate.auth.permissions._get_upload_child_translations"
        ) as get_upload_child_translations:
            response = self.client.get(self.project.get_absolute_url())

        self.assert_no_upload_placeholder(response)
        get_upload_child_translations.assert_not_called()

    def test_upload_placeholder_skips_locked_translations(self) -> None:
        self.component.locked = True
        self.component.save(update_fields=["locked"])

        with patch(
            "weblate.auth.permissions._bind_upload_child_scope",
            wraps=_bind_upload_child_scope,
        ) as bind_child:
            response = self.client.get(self.project.get_absolute_url())

        self.assert_no_upload_placeholder(response)
        bind_child.assert_not_called()

    def test_upload_placeholder_finds_eligible_translation_in_later_batch(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        locked = self.create_po(project=self.project, name="locked-upload", locked=True)
        eligible = self.create_po(project=self.project, name="eligible-upload")

        with (
            patch("weblate.auth.permissions.UPLOAD_CHECK_BATCH_SIZE", 1),
            patch(
                "weblate.auth.permissions._bind_upload_child_scope",
                wraps=_bind_upload_child_scope,
            ) as bind_child,
        ):
            response = self.client.get(self.project.get_absolute_url())

        self.assert_upload_placeholder(response, "#languages")
        checked_components = [
            call.args[1].component_id for call in bind_child.call_args_list
        ]
        self.assertEqual(checked_components[0], self.component.pk)
        self.assertEqual(checked_components[-1], eligible.pk)
        self.assertNotIn(locked.pk, checked_components)

    def test_language_upload_checks_load_inherited_agreement_in_batch(self) -> None:
        workspace = Workspace.objects.create(
            name="Upload workspace", agreement="Contributor license agreement"
        )
        self.project.workspace = workspace
        self.project.inherit_agreement = True
        self.project.save(update_fields=["workspace", "inherit_agreement"])
        parent = self.create_category(self.project)
        child = Category.objects.create(
            project=self.project, category=parent, name="Child", slug="child"
        )
        leaf = Category.objects.create(
            project=self.project, category=child, name="Leaf", slug="leaf"
        )
        self.component.category = leaf
        self.component.inherit_agreement = True
        self.component.save(update_fields=["category", "inherit_agreement"])
        self.create_po(
            project=self.project,
            category=leaf,
            name="inherited-agreement",
            inherit_agreement=True,
        )
        language = self.translation.language
        self.user.get_project_permissions(self.project)

        for scope in (
            ProjectLanguage(self.project, language),
            CategoryLanguage(parent, language),
        ):
            with self.subTest(scope=type(scope).__name__):
                self.user.cla_cache.clear()
                # The category hierarchy and agreement are loaded for the batch.
                with self.assertNumQueries(15) as queries:
                    self.assertFalse(self.user.has_perm("upload.perform", scope))
                self.assertFalse(
                    any('"trans_alert"' in query["sql"] for query in queries)
                )
                self.assertEqual(
                    self.user.cla_cache,
                    {(self.user.pk, "workspace", workspace.pk): False},
                )

    def test_upload_placeholder_requires_uploadable_child_translation(self) -> None:
        project = self.create_project(
            name="Restricted upload", slug="restricted-upload"
        )
        category = self.create_category(project)
        self.create_po(
            project=project,
            category=category,
            name="restricted-upload",
            restricted=True,
        )

        self.user.groups.clear()
        group = Group.objects.create(
            name="Restricted project upload", language_selection=SELECTION_ALL
        )
        group.projects.add(project)
        group.roles.add(Role.objects.get(name="Power user"))
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        for url in (project.get_absolute_url(), category.get_absolute_url()):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assert_no_upload_placeholder(response)

    def test_upload_placeholder_uses_component_scoped_permissions(self) -> None:
        project = self.create_project(
            name="Component scoped upload", slug="component-scoped-upload"
        )
        category = self.create_category(project)
        component = self.create_po(
            project=project,
            category=category,
            name="restricted-component-upload",
            restricted=True,
        )
        translation = component.translation_set.get(language=self.translation.language)

        self.user.groups.clear()
        group = Group.objects.create(
            name="Component scoped upload", language_selection=SELECTION_ALL
        )
        group.components.add(component)
        group.roles.add(Role.objects.get(name="Power user"))
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        for url, tab in (
            (project.get_absolute_url(), "#languages"),
            (
                ProjectLanguage(project, translation.language).get_absolute_url(),
                "#components",
            ),
            (category.get_absolute_url(), "#languages"),
            (
                CategoryLanguage(category, translation.language).get_absolute_url(),
                "#components",
            ),
            (component.get_absolute_url(), "#translations"),
        ):
            with (
                self.subTest(url=url),
                patch(
                    "weblate.auth.permissions._has_upload_child",
                    wraps=_has_upload_child,
                ) as has_upload_child,
            ):
                response = self.client.get(url)

                self.assert_upload_placeholder(response, tab)
                has_upload_child.assert_called_once()

    def test_upload_placeholder_uses_component_link_category(self) -> None:
        source_project = self.create_project(
            name="Shared upload source", slug="shared-upload-source"
        )
        shared_component = self.create_po(
            project=source_project, name="shared-category-upload"
        )
        linked_category = Category.objects.create(
            name="Linked category",
            slug="linked-category",
            project=self.project,
        )
        unrelated_category = Category.objects.create(
            name="Unrelated category",
            slug="unrelated-category",
            project=self.project,
        )
        ComponentLink.objects.create(
            component=shared_component,
            project=self.project,
            category=linked_category,
        )

        self.user.groups.clear()
        access_group = Group.objects.create(
            name="Shared target access", language_selection=SELECTION_ALL
        )
        access_group.projects.add(self.project)
        upload_group = Group.objects.create(
            name="Shared component upload", language_selection=SELECTION_ALL
        )
        upload_group.components.add(shared_component)
        upload_group.roles.add(Role.objects.get(name="Power user"))
        self.user.groups.add(access_group, upload_group)
        self.user.clear_permissions_cache()

        response = self.client.get(linked_category.get_absolute_url())
        self.assert_upload_placeholder(response, "#languages")

        response = self.client.get(unrelated_category.get_absolute_url())
        self.assert_no_upload_placeholder(response)

    def test_view_project_preloads_workflow_settings(self) -> None:
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            translation_review=True,
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.project.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Czech")
        workflow_queries = [
            query for query in queries if '"trans_workflowsetting"' in query["sql"]
        ]
        self.assertLessEqual(
            len(workflow_queries),
            1,
            "\n".join(query["sql"] for query in workflow_queries),
        )

    def test_view_category_preloads_workflow_settings(self) -> None:
        category = self.create_category(self.project)
        Component.objects.filter(pk=self.component.pk).update(category=category)
        Project.objects.filter(pk=self.project.pk).update(translation_review=True)
        self.client.get(category.get_absolute_url())
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(category.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Czech")
        workflows = [
            query for query in queries if '"trans_workflowsetting"' in query["sql"]
        ]
        self.assertEqual(
            len(workflows), 1, "\n".join(query["sql"] for query in workflows)
        )

    def test_project_component_listing_shows_inherited_license_badge(self) -> None:
        self.project.license = "MIT"
        self.project.save(update_fields=["license"])
        self.component.license = ""
        self.component.inherit_license = True
        self.component.save(update_fields=["license", "inherit_license"])

        response = self.client.get(self.project.get_absolute_url())

        self.assertContains(response, 'class="license badge">MIT</span>')

    def test_view_project_deduplicates_outgoing_shared_component(self) -> None:
        first_project = Project.objects.create(name="Shared target one", slug="target1")
        second_project = Project.objects.create(
            name="Shared target two", slug="target2"
        )
        ComponentLink.objects.create(component=self.component, project=first_project)
        ComponentLink.objects.create(component=self.component, project=second_project)

        response = self.client.get(self.project.get_absolute_url())

        component_ids = [component.pk for component in response.context["components"]]
        self.assertEqual(component_ids.count(self.component.pk), 1)

    def test_view_project_ghost(self) -> None:
        self.user.profile.languages.add(Language.objects.get(code="es"))
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, "Spanish")
        self.assertContains(response, '<input type="hidden" name="lang" value="es" />')

    def test_view_component(self) -> None:
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Test/Test")
        self.assertNotContains(response, "Spanish")

    def test_anonymous_view_component_hides_empty_password_credentials(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            repo="https://page-secret:@git.example/owner/repo"
        )
        self.client.logout()

        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(response, "https://git.example/owner/repo")
        self.assertNotContains(response, "page-secret")

    def test_view_component_upload_placeholder(self) -> None:
        response = self.client.get(self.component.get_absolute_url())

        self.assert_upload_placeholder(response, "#translations")

    def test_glossary_component_upload_placeholder(self) -> None:
        category = self.create_category(self.project)
        self.component.create_glossary()
        glossary = Component.objects.get(project=self.project, is_glossary=True)
        glossary.category = category
        self.enterContext(acting_user_context(self.user))
        glossary.save(update_fields=["category"])
        glossary_translation = glossary.translation_set.exclude(
            language=glossary.source_language
        ).first()
        if glossary_translation is None:
            glossary_translation = glossary.translation_set.first()
        self.assertIsNotNone(glossary_translation)
        assert glossary_translation is not None
        language = glossary_translation.language

        self.user.groups.clear()
        group = Group.objects.create(
            name="Glossary upload", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        group.roles.add(Role.objects.get(name="Manage glossary"))
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        for url, tab in (
            (self.project.get_absolute_url(), "#languages"),
            (
                ProjectLanguage(self.project, language).get_absolute_url(),
                "#components",
            ),
            (category.get_absolute_url(), "#languages"),
            (
                CategoryLanguage(category, language).get_absolute_url(),
                "#components",
            ),
            (glossary.get_absolute_url(), "#translations"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assert_upload_placeholder(response, tab)

    def test_view_component_ghost(self) -> None:
        self.user.profile.languages.add(Language.objects.get(code="es"))
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Spanish")
        self.assertContains(response, '<input type="hidden" name="lang" value="es" />')

    @override_settings(BASIC_LANGUAGES=set())
    def test_view_component_ghost_for_project_translation_language(self) -> None:
        language = Language.objects.get(code="fr")
        other = self.create_po_new_base(
            project=self.project,
            name="Other component",
            new_lang="add",
        )
        other.add_new_language(language, None, show_messages=False)

        self.user.profile.languages.add(language)
        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(response, "French")
        self.assertContains(response, '<input type="hidden" name="lang" value="fr" />')

    @override_settings(BASIC_LANGUAGES=set())
    def test_view_component_ghost_for_project_source_language(self) -> None:
        language = Language.objects.get(code="fr")
        self.create_po_new_base(
            project=self.project,
            name="French source component",
            source_language=language,
            new_lang="add",
        )

        self.user.profile.languages.add(language)
        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(response, "French")
        self.assertContains(response, '<input type="hidden" name="lang" value="fr" />')

    @override_settings(BASIC_LANGUAGES=set())
    def test_view_component_ghost_ignores_unrelated_language(self) -> None:
        language = Language.objects.auto_get_or_create("zz_ZZ")
        self.user.profile.languages.add(language)

        response = self.client.get(self.component.get_absolute_url())

        self.assertNotContains(
            response, '<input type="hidden" name="lang" value="zz_ZZ" />'
        )

    def test_view_component_guide(self) -> None:
        response = self.client.get(reverse("guide", kwargs=self.kw_component))
        self.assertRedirects(
            response, f"{self.component.get_absolute_url()}?alerts=1#alerts"
        )

    def test_view_translation(self) -> None:
        response = self.client.get(self.translation.get_absolute_url())
        self.assertContains(response, "Test/Test")

    def test_view_project_language_upload_placeholder(self) -> None:
        project_language = ProjectLanguage(self.project, self.translation.language)

        response = self.client.get(project_language.get_absolute_url())

        self.assert_upload_placeholder(response, "#components")

    def test_language_views_filter_restricted_components(self) -> None:
        category = self.create_category(self.project)
        project_component = self.create_po_new_base(
            project=self.project,
            name="restricted-project-language",
            new_lang="add",
            restricted=True,
        )
        category_component = self.create_po_new_base(
            project=self.project,
            category=category,
            name="restricted-category-language",
            new_lang="add",
            restricted=True,
        )
        visible_category_component = self.create_po(
            project=self.project,
            category=category,
            name="visible-category-language",
        )
        language = self.translation.language
        project_language = ProjectLanguage(self.project, language)
        category_language = CategoryLanguage(category, language)
        pages = (
            (
                project_language.get_absolute_url(),
                project_component,
                self.translation.get_absolute_url(),
                sum(
                    translation.stats.all
                    for translation in project_language.translation_set
                ),
            ),
            (
                category_language.get_absolute_url(),
                category_component,
                visible_category_component.translation_set.get(
                    language=language
                ).get_absolute_url(),
                sum(
                    translation.stats.all
                    for translation in category_language.translation_set
                ),
            ),
        )

        for component in (project_component, category_component):
            self.assertTrue(component.can_add_new_language(self.user, fast=True))

        self.user.clear_permissions_cache()
        for url, component, visible_url, expected_total in pages:
            with self.subTest(url=url, user="project-access"):
                response = self.client.get(url)
                self.assertNotContains(response, component.name, status_code=200)
                self.assertContains(response, visible_url)
                self.assertEqual(response.context["language_stats"].all, expected_total)

        self.client.logout()
        for url, component, visible_url, expected_total in pages:
            with self.subTest(url=url, user="anonymous"):
                response = self.client.get(url)
                self.assertNotContains(response, component.name, status_code=200)
                self.assertContains(response, visible_url)
                self.assertEqual(response.context["language_stats"].all, expected_total)

        group = Group.objects.create(
            name="Restricted language page access", language_selection=SELECTION_ALL
        )
        group.components.add(project_component, category_component)
        group.roles.add(Role.objects.get(name="Power user"))
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.client.login(username="testuser", password="testpassword")
        for url, component, visible_url, expected_total in pages:
            with self.subTest(url=url, user="component-access"):
                response = self.client.get(url)
                self.assertContains(response, component.name, status_code=200)
                self.assertContains(response, visible_url)
                self.assertEqual(response.context["language_stats"].all, expected_total)

    def test_view_translation_others(self) -> None:
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            other = Component.objects.create(
                name="RESX component",
                slug="resx",
                project=self.project,
                repo="weblate://test/test",
                file_format="resx",
                filemask="resx/*.resx",
                template="resx/en.resx",
                new_lang="add",
            )
        # Existing translation
        response = self.client.get(self.translation.get_absolute_url())
        self.assertContains(response, other.name)
        # Ghost translation
        kwargs = {"path": [*self.component.get_url_path(), "it"]}
        response = self.client.get(reverse("show", kwargs=kwargs))
        self.assertContains(response, other.name)

    def test_view_translation_others_filter_restricted_components(self) -> None:
        hidden = self.create_po(project=self.project, name="Hidden translation peer")
        hidden.restricted = True
        hidden.save(update_fields=["restricted"])
        visible = self.create_po(project=self.project, name="Visible translation peer")
        hidden_translation = hidden.translation_set.get(
            language=self.translation.language
        )
        visible_translation = visible.translation_set.get(
            language=self.translation.language
        )

        for viewer in ("member", "anonymous"):
            if viewer == "anonymous":
                self.client.logout()
            for url in (
                self.translation.get_absolute_url(),
                self.translation.get_translate_url(),
            ):
                with self.subTest(viewer=viewer, url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    if url == self.translation.get_absolute_url():
                        self.assertContains(response, visible.name)
                        self.assertContains(
                            response, visible_translation.get_absolute_url()
                        )
                    self.assertNotContains(response, hidden.name)
                    self.assertNotContains(
                        response, hidden_translation.get_absolute_url()
                    )
            self.assertEqual(
                self.client.get(hidden_translation.get_absolute_url()).status_code, 404
            )

        group = Group.objects.create(
            name="Restricted translation peer access",
            language_selection=SELECTION_ALL,
        )
        group.components.add(hidden)
        group.roles.add(Role.objects.get(name="Power user"))
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.client.login(username="testuser", password="testpassword")
        response = self.client.get(self.translation.get_absolute_url())
        self.assertContains(response, hidden.name)

    def test_restricted_ghosts_do_not_hide_visible_peer(self) -> None:
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            components = [
                Component.objects.create(
                    name=f"Ghost peer {index}",
                    slug=f"ghost-peer-{index}",
                    project=self.project,
                    repo="weblate://test/test",
                    file_format="resx",
                    filemask="resx/*.resx",
                    template="resx/en.resx",
                    new_lang="add",
                )
                for index in range(5)
            ]
        Component.objects.filter(pk__in=[item.pk for item in components[1:]]).update(
            restricted=True
        )
        response = self.client.get(
            reverse("show", kwargs={"path": [*self.component.get_url_path(), "it"]})
        )

        self.assertContains(response, components[0].name)
        for hidden in components[1:]:
            self.assertNotContains(response, hidden.name)

    def test_translate_other_occurrences_component_queries_do_not_scale(self) -> None:
        unit = self.get_unit()

        self.create_po(project=self.project, name="other-1")
        baseline_queries = self.count_translate_other_occurrence_relation_queries(unit)

        for index in range(2, 5):
            self.create_po(project=self.project, name=f"other-{index}")

        self.assertEqual(
            self.count_translate_other_occurrence_relation_queries(unit),
            baseline_queries,
        )

    def count_translate_other_occurrence_relation_queries(self, unit: Unit) -> int:
        session = self.client.session
        for key in list(session.keys()):
            if key.startswith("search_"):
                del session[key]
        session.save()

        response = self.client.get(
            unit.translation.get_translate_url(), {"checksum": unit.checksum}
        )
        self.assertContains(response, "Other occurrences")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                unit.translation.get_translate_url(), {"checksum": unit.checksum}
            )

        self.assertContains(response, "Other occurrences")

        return sum(
            (
                'FROM "trans_component"' in query["sql"]
                and 'WHERE "trans_component"."id" =' in query["sql"]
            )
            or (
                'FROM "trans_project"' in query["sql"]
                and 'WHERE "trans_project"."id" =' in query["sql"]
            )
            for query in queries
        )

    def test_view_unit(self) -> None:
        unit = self.get_unit()
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, "Hello, world!")

    def test_font_monospace_flag(self) -> None:
        unit = self.get_unit()
        response = self.client.get(unit.get_absolute_url())
        self.assertNotContains(response, "font-monospace")

        source = unit.source_unit
        source.extra_flags = "font-monospace"
        source.save()

        unit = self.get_unit()
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, "font-monospace")

    def test_view_component_list(self) -> None:
        clist = ComponentList.objects.create(name="TestCL", slug="testcl")
        clist.components.add(self.component)
        response = self.client.get(reverse("component-list", kwargs={"name": "testcl"}))
        self.assertContains(response, "TestCL")
        self.assertContains(response, self.component.name)

    def test_view_empty_component_list_denied(self) -> None:
        ComponentList.objects.create(name="TestCL", slug="testcl")

        response = self.client.get(reverse("component-list", kwargs={"name": "testcl"}))

        self.assertEqual(response.status_code, 404)

    def test_view_restricted_component_list_denied(self) -> None:
        restricted_component = self.create_po(
            project=self.project, name="Restricted", restricted=True
        )
        clist = ComponentList.objects.create(name="RestrictedCL", slug="restrictedcl")
        clist.components.add(restricted_component)

        response = self.client.get(
            reverse("component-list", kwargs={"name": "restrictedcl"})
        )

        self.assertEqual(response.status_code, 404)

    def test_view_empty_component_list_with_management_permission(self) -> None:
        clist = ComponentList.objects.create(name="TestCL", slug="testcl")
        clist.autocomponentlist_set.create(
            project_match="^internal-", component_match="^.*$"
        )
        group = Group.objects.create(
            name="Component list managers", language_selection=SELECTION_ALL
        )
        role = Role.objects.create(name="Component list management")
        role.permissions.add(Permission.objects.get(codename="componentlist.edit"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.client.login(username="testuser", password="testpassword")

        response = self.client.get(reverse("component-list", kwargs={"name": "testcl"}))

        self.assertContains(response, "TestCL")

    def test_view_private_component_list_with_management_permission(self) -> None:
        private_project = self.create_project(
            name="Private", slug="private", access_control=Project.ACCESS_PRIVATE
        )
        private_component = self.create_po(project=private_project, name="Private")
        clist = ComponentList.objects.create(name="PrivateCL", slug="privatecl")
        clist.components.add(private_component)
        group = Group.objects.create(
            name="Component list managers", language_selection=SELECTION_ALL
        )
        role = Role.objects.create(name="Component list management")
        role.permissions.add(Permission.objects.get(codename="componentlist.edit"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.client.login(username="testuser", password="testpassword")

        response = self.client.get(
            reverse("component-list", kwargs={"name": "privatecl"})
        )

        self.assertContains(response, "PrivateCL")

    def test_view_category(self) -> None:
        category = self.create_category(self.project)
        cat_component = self.create_po(
            project=self.project, category=category, name="Category Component"
        )
        response = self.client.get(category.get_absolute_url())
        self.assertContains(response, category.name)
        self.assertContains(response, cat_component.name)
        self.assertNotContains(response, "Spanish")

        self.user.profile.languages.add(Language.objects.get(code="es"))
        response = self.client.get(category.get_absolute_url())
        self.assertContains(response, category.name)
        self.assertContains(response, cat_component.name)
        self.assertContains(response, "Spanish")

    def test_view_category_upload_placeholder(self) -> None:
        category = self.create_category(self.project)
        self.create_po(
            project=self.project, category=category, name="Category Component"
        )

        response = self.client.get(category.get_absolute_url())

        self.assert_upload_placeholder(response, "#languages")

    def test_view_category_language_upload_placeholder(self) -> None:
        category = self.create_category(self.project)
        self.create_po(
            project=self.project, category=category, name="Category Component"
        )
        category_language = CategoryLanguage(category, self.translation.language)

        response = self.client.get(category_language.get_absolute_url())

        self.assert_upload_placeholder(response, "#components")

    def test_category_language_upload_placeholder_respects_suggestions(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])

        self.user.groups.clear()
        role = Role.objects.create(name="Upload suggestions")
        role.permissions.add(
            Permission.objects.get(codename="suggestion.add"),
            Permission.objects.get(codename="upload.perform"),
        )
        group = Group.objects.create(
            name="Upload suggestions", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        category_language = CategoryLanguage(category, self.translation.language)

        response = self.client.get(category_language.get_absolute_url())

        self.assert_upload_placeholder(response, "#components")

        self.component.enable_suggestions = False
        self.component.save(update_fields=["enable_suggestions"])
        self.user.clear_permissions_cache()
        category_language = CategoryLanguage(category, self.translation.language)

        response = self.client.get(category_language.get_absolute_url())

        self.assert_no_upload_placeholder(response)

        self.component.enable_suggestions = True
        self.component.save(update_fields=["enable_suggestions"])
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            enable_suggestions=False,
        )
        self.user.clear_permissions_cache()
        category_language = CategoryLanguage(category, self.translation.language)

        response = self.client.get(category_language.get_absolute_url())

        self.assertNotContains(response, "Upload translation")


class BasicMonolingualViewTest(BasicViewTest):
    def create_component(self):
        return self.create_po_mono()


class SourceStringsTest(ViewTestCase):
    def test_edit_priority(self) -> None:
        # Need extra power
        self.user.is_superuser = True
        self.user.save()

        source = self.get_unit().source_unit
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}),
            {"extra_flags": "priority:60"},
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit()
        self.assertEqual(unit.priority, 60)

    def test_edit_readonly(self) -> None:
        # Need extra power
        self.user.is_superuser = True
        self.user.save()

        unit = self.get_unit()
        old_state = unit.state
        source = unit.source_unit
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}),
            {"extra_flags": "read-only"},
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit()
        self.assertTrue(unit.readonly)
        self.assertNotEqual(unit.state, old_state)

        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}), {"extra_flags": ""}
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit()
        self.assertFalse(unit.readonly)
        self.assertEqual(unit.state, old_state)

    def test_edit_context(self) -> None:
        # Need extra power
        self.user.is_superuser = True
        self.user.save()

        source = self.get_unit().source_unit
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}),
            {"explanation": "Extra context"},
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit().source_unit
        self.assertEqual(unit.context, "")
        self.assertEqual(unit.explanation, "Extra context")

    def test_glossary_context_flags_require_glossary_edit(self) -> None:
        self.component.create_glossary()
        glossary = Component.objects.get(project=self.project, is_glossary=True)
        source = glossary.source_translation.add_unit(
            None, "", source="glossary-term", author=self.user
        )
        self.assertIsNotNone(source)
        assert source is not None
        url = reverse("edit_context", kwargs={"pk": source.pk})

        group = Group.objects.get(name="Users")
        group.roles.set([Role.objects.get(name="Edit source")])
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("source.edit", source.translation))
        self.assertFalse(self.user.has_perm("glossary.edit", source.translation))

        response = self.client.post(
            url, {"explanation": "Forged context", "extra_flags": "terminology"}
        )
        self.assertEqual(response.status_code, 403)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "")
        self.assertEqual(source.explanation, "")
        self.assertFalse(source.labels.exists())

        response = self.client.post(url, {"explanation": "Allowed context"})
        self.assertRedirects(response, source.get_absolute_url())
        source.refresh_from_db()
        self.assertEqual(source.explanation, "Allowed context")

        response = self.client.post(
            url, {"edit_flags": "1", "source_flags": "terminology"}
        )
        self.assertEqual(response.status_code, 403)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "")

        group.roles.add(Role.objects.get(name="Manage glossary"))
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("meta:unit.flag", source.translation))
        response = self.client.post(
            url, {"explanation": "Allowed context", "extra_flags": "terminology"}
        )
        self.assertRedirects(response, source.get_absolute_url())
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "terminology")

        group.roles.remove(Role.objects.get(name="Manage glossary"))
        self.user.clear_permissions_cache()
        response = self.client.post(
            url, {"explanation": "Forged removal", "extra_flags": ""}
        )
        self.assertEqual(response.status_code, 403)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "terminology")
        self.assertEqual(source.explanation, "Allowed context")

    def test_non_glossary_context_flags_allow_source_edit(self) -> None:
        group = Group.objects.get(name="Users")
        group.roles.set([Role.objects.get(name="Edit source")])
        self.user.clear_permissions_cache()
        source = self.get_unit().source_unit
        self.assertTrue(self.user.has_perm("source.edit", source.translation))

        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}),
            {"extra_flags": "ignore-same"},
        )
        self.assertRedirects(response, source.get_absolute_url())
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "ignore-same")

    def test_edit_context_hides_private_unit(self) -> None:
        private_project = self.create_project(
            name="Private source",
            slug="private-source",
            access_control=Project.ACCESS_PRIVATE,
        )
        private_component = self.create_po(
            project=private_project, name="private-source"
        )
        private_translation = private_component.translation_set.get(language_code="cs")
        unit = self.get_unit(translation=private_translation).source_unit

        response = self.client.post(
            reverse("edit_context", kwargs={"pk": unit.pk}),
            {"explanation": "Extra context"},
        )
        self.assertEqual(response.status_code, 404)

    def test_edit_check_flags(self) -> None:
        # Need extra power
        self.user.is_superuser = True
        self.user.save()

        source = self.get_unit().source_unit
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}),
            {"extra_flags": "ignore-same"},
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit().source_unit
        self.assertEqual(unit.extra_flags, "ignore-same")

    def test_view_source(self) -> None:
        kwargs = {"path": [*self.component.get_url_path(), "en"]}
        response = self.client.get(reverse("show", kwargs=kwargs))
        self.assertContains(response, "Test/Test")

    def test_matrix(self) -> None:
        response = self.client.get(reverse("matrix", kwargs=self.kw_component))
        self.assertContains(response, "Czech")

    def test_matrix_load(self) -> None:
        url = (
            f"{reverse('matrix-load', kwargs=self.kw_component)}"
            "?offset=0&lang=cs&lang=de"
        )
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertContains(response, 'lang="cs"')
        self.assertContains(response, 'lang="de"')

        unit_queries = [
            query
            for query in queries
            if 'FROM "trans_unit"' in query["sql"]
            and query["sql"].lstrip().upper().startswith("SELECT")
        ]
        self.assertEqual(len(unit_queries), 2)

    def test_matrix_load_deduplicates_languages(self) -> None:
        url = reverse("matrix-load", kwargs=self.kw_component)
        distinct = self.client.get(f"{url}?offset=0&lang=de&lang=cs")
        repeated = self.client.get(
            f"{url}?offset=0&lang=de&lang=cs&lang=de&lang=cs&lang=cs"
        )
        self.assertContains(distinct, 'lang="de"')
        self.assertContains(distinct, 'lang="cs"')
        self.assertLess(
            distinct.content.index(b'lang="de"'),
            distinct.content.index(b'lang="cs"'),
        )
        self.assertEqual(repeated.content, distinct.content)

    def test_toggle_flags(self) -> None:
        # Need extra power
        self.user.is_superuser = True
        self.user.save()

        source = self.get_unit().source_unit
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}), {"addflag": "read-only"}
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit()
        self.assertIn("read-only", unit.all_flags)

        source = self.get_unit().source_unit
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}), {"addflag": "read-only"}
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit()
        self.assertIn("read-only", unit.all_flags)

        response = self.client.post(
            reverse("edit_context", kwargs={"pk": source.pk}),
            {"removeflag": "read-only"},
        )
        self.assertRedirects(response, source.get_absolute_url())

        unit = self.get_unit()
        self.assertNotIn("read-only", unit.all_flags)
