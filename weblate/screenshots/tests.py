# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os.path
import runpy
import tempfile
from datetime import timedelta
from importlib import import_module
from io import BytesIO
from pathlib import Path
from shutil import copyfile, rmtree
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx2
from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.http import StreamingHttpResponse
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from lxml import html
from PIL import Image
from rapidfuzz import fuzz, process
from rest_framework.test import APITestCase

from weblate.auth.data import SELECTION_ALL, SELECTION_MANUAL
from weblate.auth.models import Group, Permission, Role, User
from weblate.lang.models import Language
from weblate.screenshots.apps import check_screenshot_storage
from weblate.screenshots.models import Screenshot, ScreenshotOCR
from weblate.screenshots.ocr import (
    OCR_LINE_LIMIT,
    OCR_TEXT_LENGTH_LIMIT,
    OCR_WORDS_PER_LINE_LIMIT,
    TESSERACT_DOWNLOAD_ATTEMPTS,
    TESSERACT_DOWNLOAD_TIMEOUT,
    OCRLine,
    download_tesseract_data,
    ensure_ocr,
    ensure_tesseract_language,
    get_tesseract,
    ocr_get_lines,
)
from weblate.screenshots.tasks import cleanup_screenshot_files, recognize_screenshot
from weblate.screenshots.utils import normalize_screenshot_filename
from weblate.screenshots.views import OCR_MATCH_PART_LIMIT, ocr_match_parts
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Alert, Change, Component, Project, Translation, Unit
from weblate.trans.tests.test_models import RepoTestCase
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.trans.tests.utils import create_test_user, get_test_file
from weblate.utils.celery import delete_task_metadata, get_task_metadata
from weblate.utils.db import adjust_similarity_threshold
from weblate.utils.docs import get_doc_url
from weblate.utils.forms import AssetImageField
from weblate.utils.hash import calculate_hash
from weblate.utils.tests import http_mock

TEST_SCREENSHOT = get_test_file("screenshot.png")
PUBLIC_TEST_ADDRESS = "93.184.216.34"
PRIVATE_TEST_ADDRESS = "127.0.0.1"
PUBLIC_GETADDRINFO = [(0, 0, 0, "", (PUBLIC_TEST_ADDRESS, 443))]
PRIVATE_GETADDRINFO = [(0, 0, 0, "", (PRIVATE_TEST_ADDRESS, 443))]


class ScreenshotImageValidationTest(SimpleTestCase):
    def test_unsupported_image_plugin_is_not_opened(self) -> None:
        ico = BytesIO()
        Image.new("RGBA", (16, 16)).save(ico, format="ICO")
        image = SimpleUploadedFile("screenshot.png", ico.getvalue())

        with (
            patch("PIL.IcoImagePlugin.IcoImageFile._open") as open_ico,
            self.assertRaises(ValidationError),
        ):
            AssetImageField().clean(image)
        open_ico.assert_not_called()

    def test_normalize_filename(self) -> None:
        for image_format, names in (
            ("PNG", ("test.pngrawtrue", "test.html", "test", "test.jpg")),
            ("JPEG", ("test.png", "test.html")),
            ("GIF", ("test.png",)),
            ("WEBP", ("test.png",)),
        ):
            content = BytesIO()
            Image.new("RGB", (2, 2)).save(content, format=image_format)
            extension = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}[
                image_format
            ]
            for name in names:
                with self.subTest(format=image_format, name=name):
                    image = SimpleUploadedFile(name, content.getvalue())
                    self.assertEqual(
                        normalize_screenshot_filename(image), f"test.{extension}"
                    )
                    self.assertEqual(image.tell(), 0)

    def test_preserve_matching_extensions(self) -> None:
        for image_format, extensions in (
            ("PNG", ("png", "PNG", "apng")),
            ("JPEG", ("jpg", "jpeg", "jpe", "JPEG")),
            ("GIF", ("gif",)),
            ("WEBP", ("webp",)),
        ):
            content = BytesIO()
            Image.new("RGB", (2, 2)).save(content, format=image_format)
            for extension in extensions:
                name = f"test.{extension}"
                with self.subTest(name=name):
                    image = SimpleUploadedFile(name, content.getvalue())
                    self.assertEqual(normalize_screenshot_filename(image), name)

    def test_normalize_rejects_invalid_images(self) -> None:
        bitmap = BytesIO()
        Image.new("RGB", (2, 2)).save(bitmap, format="BMP")
        large = BytesIO()
        Image.new("RGB", (2001, 1)).save(large, format="PNG")
        for content in (
            b"<html>not an image</html>",
            bitmap.getvalue(),
            large.getvalue(),
        ):
            with self.subTest(content=content[:20]), self.assertRaises(ValidationError):
                normalize_screenshot_filename(SimpleUploadedFile("test.png", content))

    @override_settings(ALLOWED_ASSET_SIZE=10)
    def test_normalize_rejects_oversized_image(self) -> None:
        with self.assertRaises(ValidationError):
            normalize_screenshot_filename(
                SimpleUploadedFile(
                    "test.pngrawtrue", Path(TEST_SCREENSHOT).read_bytes()
                )
            )

    def test_rejects_invalid_extension(self) -> None:
        image = SimpleUploadedFile(
            "screenshot.html",
            Path(TEST_SCREENSHOT).read_bytes(),
            content_type="image/png",
        )

        with self.assertRaises(ValidationError) as error:
            Screenshot.validate_image_file(image)

        self.assertEqual(error.exception.error_list[0].code, "invalid_extension")


class ScreenshotExtensionMigrationTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        media_root = self.enterContext(
            tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        )
        self.enterContext(override_settings(MEDIA_ROOT=media_root))
        self.migration = import_module(
            "weblate.screenshots.migrations.0002_repair_image_extensions"
        )
        self.migration_apps = (
            MigrationLoader(connection)
            .project_state([("screenshots", "0001_squashed_weblate_5")])
            .apps
        )
        self.screenshot_model = self.migration_apps.get_model(
            "screenshots", "Screenshot"
        )

    def create_screenshot(self, name: str, content: bytes | None = None) -> Screenshot:
        screenshot = self.screenshot_model.objects.create(
            name=name,
            translation_id=self.component.source_translation.pk,
            user_id=self.user.pk,
        )
        screenshot.image.save(
            name,
            File(
                BytesIO(
                    Path(TEST_SCREENSHOT).read_bytes() if content is None else content
                )
            ),
        )
        return screenshot

    def migrate_images(self) -> None:
        self.migration.repair_image_extensions(
            self.migration_apps, SimpleNamespace(connection=connection)
        )

    def test_repair_and_cleanup(self) -> None:
        originals = [
            self.create_screenshot(name)
            for name in (
                "collision.png",
                "collision.pngrawtrue",
                "collision.html",
                "missing-extension",
                "wrong.jpg",
                "matching.PNG",
            )
        ]
        shared = self.screenshot_model.objects.create(
            name="Shared image",
            image=originals[1].image.name,
            translation_id=self.component.source_translation.pk,
        )
        old_names = [screenshot.image.name or "" for screenshot in originals]
        timestamps = [screenshot.timestamp for screenshot in originals]
        self.migrate_images()
        for index, screenshot in enumerate(originals):
            screenshot.refresh_from_db()
            assert screenshot.image.name is not None
            self.assertEqual(screenshot.timestamp, timestamps[index])
            self.assertEqual(screenshot.user_id, self.user.pk)
            with screenshot.image.open("rb") as image:
                self.assertEqual(image.read(), Path(TEST_SCREENSHOT).read_bytes())
            if index in {0, 5}:
                self.assertEqual(screenshot.image.name, old_names[index])
            else:
                self.assertTrue(screenshot.image.name.endswith(".png"))
                self.assertNotEqual(screenshot.image.name, old_names[index])
            self.assertTrue(screenshot.image.storage.exists(old_names[index]))
        shared.refresh_from_db()
        self.assertEqual(shared.image.name, originals[1].image.name)
        names = [screenshot.image.name or "" for screenshot in originals]
        self.assertEqual(len(set(names)), len(originals))
        self.migrate_images()
        self.assertEqual(
            set(self.screenshot_model.objects.values_list("image", flat=True)),
            set(names),
        )
        cleanup_screenshot_files()
        for index, screenshot in enumerate(originals):
            assert screenshot.image.name is not None
            self.assertTrue(screenshot.image.storage.exists(screenshot.image.name))
            self.assertEqual(
                screenshot.image.storage.exists(old_names[index]), index in {0, 5}
            )

    def test_skip_missing_and_invalid_images(self) -> None:
        invalid = self.create_screenshot("invalid.html", b"<html>not an image</html>")
        missing = self.create_screenshot("missing.pngrawtrue")
        assert missing.image.name is not None
        missing.image.storage.delete(missing.image.name)
        large = BytesIO()
        Image.new("RGB", (2001, 1)).save(large, format="PNG")
        oversized = self.create_screenshot("large.pngrawtrue", large.getvalue())
        names = {
            item.pk: item.image.name or "" for item in (invalid, missing, oversized)
        }
        with self.assertLogs("weblate.screenshots", level="WARNING") as logs:
            self.migrate_images()
        self.assertEqual(len(logs.output), 3)
        for screenshot in (invalid, missing, oversized):
            screenshot.refresh_from_db()
            self.assertEqual(screenshot.image.name, names[screenshot.pk])
            self.assertTrue(any(names[screenshot.pk] in line for line in logs.output))

    def test_storage_failure_preserves_reference(self) -> None:
        screenshot = self.create_screenshot("test.pngrawtrue")
        old_name = screenshot.image.name
        # ruff: ignore[private-member-access]
        storage = self.screenshot_model._meta.get_field("image").storage
        with (
            patch.object(storage, "save", side_effect=OSError("Storage unavailable")),
            self.assertRaisesMessage(OSError, "Storage unavailable"),
        ):
            self.migrate_images()
        screenshot.refresh_from_db()
        self.assertEqual(screenshot.image.name, old_name)
        self.assertTrue(storage.exists(old_name))

    def test_populated_upgrade_scripts(self) -> None:
        scripts = Path(__file__).resolve().parents[2] / "ci" / "migrate-scripts"
        for name in ("MissingScreenshots", "UnusedScreenshot"):
            Alert.objects.update_or_create(
                component=self.component,
                name=name,
                defaults={"details": {"migration_test": True}},
            )
        runpy.run_path(str(scripts / "setup-screenshot-extensions.py"))
        self.assertEqual(
            set(
                Alert.objects.filter(
                    component=self.component, details__migration_test=True
                ).values_list("name", flat=True)
            ),
            {"MissingScreenshots", "UnusedScreenshot"},
        )
        with self.assertLogs("weblate.screenshots", level="WARNING"):
            self.migrate_images()
        runpy.run_path(str(scripts / "assert-screenshot-extensions.py"))

    def test_supported_formats_and_aliases(self) -> None:
        screenshots = []
        for image_format, extension in (
            ("JPEG", "jpg"),
            ("GIF", "gif"),
            ("WEBP", "webp"),
        ):
            content = BytesIO()
            Image.new("RGB", (2, 2)).save(content, format=image_format)
            screenshot = self.create_screenshot(
                f"test-{image_format}.html", content.getvalue()
            )
            screenshots.append((screenshot, extension))
        content = BytesIO()
        Image.new("RGB", (2, 2)).save(content, format="JPEG")
        jpeg = self.create_screenshot("matching.jpeg", content.getvalue())
        jpeg_name = jpeg.image.name
        self.migrate_images()
        for screenshot, extension in screenshots:
            screenshot.refresh_from_db()
            assert screenshot.image.name is not None
            self.assertTrue(screenshot.image.name.endswith(f".{extension}"))
        jpeg.refresh_from_db()
        self.assertEqual(jpeg.image.name, jpeg_name)

    def test_database_failure_preserves_original_file(self) -> None:
        screenshot = self.create_screenshot("test.pngrawtrue")
        old_name = screenshot.image.name
        with (
            patch(
                "django.db.models.query.QuerySet.update",
                side_effect=RuntimeError("Database unavailable"),
            ),
            self.assertRaisesMessage(RuntimeError, "Database unavailable"),
        ):
            self.migrate_images()
        screenshot.refresh_from_db()
        self.assertEqual(screenshot.image.name, old_name)
        assert old_name is not None
        self.assertTrue(screenshot.image.storage.exists(old_name))
        self.assertTrue(screenshot.image.storage.exists("screenshots/test.png"))
        self.migrate_images()
        screenshot.refresh_from_db()
        self.assertNotEqual(screenshot.image.name, old_name)
        with screenshot.image.open("rb") as image:
            self.assertEqual(image.read(), Path(TEST_SCREENSHOT).read_bytes())


class TesseractDataTest(TestCase):
    def test_norwegian_ocr_language(self) -> None:
        with (
            patch("tesserocr.PyTessBaseAPI") as api,
            patch("weblate.screenshots.ocr.ensure_tesseract_language") as ensure,
        ):
            for code in ("nb", "nb_NO"):
                with self.subTest(code=code), get_tesseract(Language(code=code)):
                    ensure.assert_called_with("nor")
                    self.assertEqual(api.call_args.kwargs["lang"], "nor")

    @staticmethod
    def get_http_error(status_code: int) -> httpx2.HTTPStatusError:
        request = httpx2.Request("GET", "https://example.com/tesseract")
        response = httpx2.Response(status_code, request=request)
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as error:
            return error
        raise AssertionError

    def test_cached_data(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            tessdata = Path(cache_dir) / "tesseract"
            tessdata.mkdir()
            (tessdata / "eng.traineddata").write_bytes(b"english")
            (tessdata / "osd.traineddata").write_bytes(b"orientation")

            with (
                override_settings(CACHE_DIR=cache_dir),
                patch("weblate.screenshots.ocr.WeblateLock"),
                patch("weblate.screenshots.ocr.fetch_url") as fetch_url,
            ):
                ensure_tesseract_language("eng")

        fetch_url.assert_not_called()

    def test_cache_directory_creation_is_race_safe(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            tessdata = Path(cache_dir) / "tesseract"
            with (
                override_settings(CACHE_DIR=cache_dir),
                patch("weblate.screenshots.ocr.WeblateLock"),
                patch("weblate.screenshots.ocr.os.makedirs") as makedirs,
                patch("weblate.screenshots.ocr.download_tesseract_data"),
            ):
                ensure_tesseract_language("eng")

        makedirs.assert_called_once_with(str(tessdata), exist_ok=True)

    def test_transient_errors_are_retried(self) -> None:
        request = httpx2.Request("GET", "https://example.com/eng")
        response = MagicMock(content=b"trained data")
        with tempfile.TemporaryDirectory() as cache_dir:
            target = Path(cache_dir) / "eng.traineddata"
            with (
                patch(
                    "weblate.screenshots.ocr.fetch_url",
                    side_effect=[
                        httpx2.ReadError("connection reset", request=request),
                        httpx2.RemoteProtocolError(
                            "server disconnected",
                            request=request,
                        ),
                        response,
                    ],
                ) as fetch_url,
                patch("weblate.screenshots.ocr.sleep") as sleep,
            ):
                download_tesseract_data("https://example.com/eng", str(target))

            self.assertEqual(target.read_bytes(), b"trained data")
            self.assertEqual(list(Path(cache_dir).iterdir()), [target])

        self.assertEqual(fetch_url.call_count, TESSERACT_DOWNLOAD_ATTEMPTS)
        fetch_url.assert_called_with(
            "GET",
            "https://example.com/eng",
            follow_redirects=True,
            timeout=TESSERACT_DOWNLOAD_TIMEOUT,
            max_response_size=64 * 1024 * 1024,
        )
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (2,)])

    def test_permanent_error_is_not_retried(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            target = Path(cache_dir) / "eng.traineddata"
            with (
                patch(
                    "weblate.screenshots.ocr.fetch_url",
                    side_effect=self.get_http_error(404),
                ) as fetch_url,
                self.assertRaises(httpx2.HTTPStatusError),
            ):
                download_tesseract_data("https://example.com/eng", str(target))

            self.assertFalse(target.exists())

        fetch_url.assert_called_once()

    def test_exhausted_retries_leave_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            target = Path(cache_dir) / "eng.traineddata"
            with (
                patch(
                    "weblate.screenshots.ocr.fetch_url",
                    side_effect=httpx2.TimeoutException("timed out"),
                ) as fetch_url,
                patch("weblate.screenshots.ocr.sleep"),
                self.assertRaises(httpx2.TimeoutException),
            ):
                download_tesseract_data("https://example.com/eng", str(target))

            self.assertEqual(list(Path(cache_dir).iterdir()), [])

        self.assertEqual(fetch_url.call_count, TESSERACT_DOWNLOAD_ATTEMPTS)

    def test_interrupted_install_removes_temporary_file(self) -> None:
        response = MagicMock(content=b"trained data")
        with tempfile.TemporaryDirectory() as cache_dir:
            target = Path(cache_dir) / "eng.traineddata"
            with (
                patch("weblate.screenshots.ocr.fetch_url", return_value=response),
                patch(
                    "weblate.screenshots.ocr.os.replace",
                    side_effect=OSError("No space left on device"),
                ),
                self.assertRaises(OSError),
            ):
                download_tesseract_data("https://example.com/eng", str(target))

            self.assertEqual(list(Path(cache_dir).iterdir()), [])


class LanguageScopedScreenshotMixin:
    user: User
    project: Project

    def make_language_scoped_user(self, language_code: str, *permissions: str) -> None:
        self.user.groups.clear()
        self.project.remove_user(self.user)
        group = Group.objects.create(
            name="Language scoped screenshots",
            language_selection=SELECTION_MANUAL,
        )
        group.projects.add(self.project)
        group.languages.add(Language.objects.get(code=language_code))
        role = Role.objects.create(name="Language scoped screenshots")
        role.permissions.set(Permission.objects.filter(codename__in=permissions))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()


class ViewTest(LanguageScopedScreenshotMixin, FixtureTestCase):
    def test_list_empty(self) -> None:
        response = self.client.get(reverse("screenshots", kwargs=self.kw_component))
        self.assertContains(response, "Screenshots")
        self.assertContains(
            response, get_doc_url("admin/translating", "screenshots", user=self.user)
        )
        self.assertContains(response, 'aria-describedby="screenshots-list-search-help"')
        self.assertContains(response, 'id="screenshots-list-search-help"')
        self.assertContains(response, "Search screenshot names.")
        self.assertContains(
            response, get_doc_url("user/search", "search-screenshots", user=self.user)
        )

    def test_list_paste_button(self) -> None:
        self.make_manager()
        response = self.client.get(reverse("screenshots", kwargs=self.kw_component))
        self.assertContains(response, 'id="paste-screenshot-btn"')
        document = html.fromstring(response.content)
        container = document.get_element_by_id("screenshot-form-container")
        form = container.xpath("ancestor::form[1]")[0]
        self.assertEqual(
            len(form.xpath('.//input[@name="csrfmiddlewaretoken"]')),
            1,
        )
        button = document.get_element_by_id("paste-screenshot-btn")
        self.assertEqual(button.get("class"), "btn btn-outline-secondary")
        parent = button.getparent()
        assert parent is not None
        self.assertEqual(parent.get("class"), "input-group")
        previous = button.getprevious()
        assert previous is not None
        self.assertEqual(previous.get("id"), "id_image")

    def do_upload(self, **kwargs):
        with open(TEST_SCREENSHOT, "rb") as handle:
            data = {
                "image": handle,
                "name": "Obrazek",
                "translation": self.component.source_translation.pk,
            }
            data.update(kwargs)
            return self.client.post(
                reverse("screenshots", kwargs=self.kw_component),
                data,
                follow=True,
            )

    def test_upload_denied(self) -> None:
        response = self.do_upload()
        self.assertEqual(response.status_code, 403)

    def test_upload_language_scope(self) -> None:
        self.make_language_scoped_user("cs", "screenshot.add")
        czech = self.get_translation("cs")
        english = self.get_translation("en")

        response = self.client.get(reverse("screenshots", kwargs=self.kw_component))
        self.assertEqual(
            list(
                response.context["add_form"]
                .fields["translation"]
                .queryset.values_list("pk", flat=True)
            ),
            [czech.pk],
        )

        with patch("weblate.screenshots.forms.ScreenshotForm.download_image") as fetch:
            response = self.client.post(
                reverse("screenshots", kwargs=self.kw_component),
                {
                    "image_url": "https://example.com/screenshot.png",
                    "name": "English",
                    "translation": english.pk,
                },
            )
        self.assertEqual(response.status_code, 403)
        fetch.assert_not_called()
        self.assertFalse(Screenshot.objects.exists())

        response = self.do_upload(translation=czech.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Screenshot.objects.get().translation, czech)

    def test_upload(self) -> None:
        self.make_manager()
        response = self.do_upload()
        self.assertContains(response, "Obrazek")
        self.assertContains(
            response,
            "Search for source strings or find strings in the image.",
        )
        self.assertEqual(Screenshot.objects.count(), 1)
        uploaded_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_UPLOADED,
            screenshot=Screenshot.objects.get(),
        )
        self.assertEqual(uploaded_changes.count(), 1)
        self.assertEqual(uploaded_changes[0].user, self.user)

    def test_upload_without_repository_access_ignores_path(self) -> None:
        self.make_language_scoped_user("en", "screenshot.add")
        response = self.client.get(reverse("screenshots", kwargs=self.kw_component))
        field = html.fromstring(response.content).get_element_by_id(
            "id_repository_filename"
        )
        self.assertIn("disabled", field.attrib)
        self.assertContains(
            response, "Repository access is required to change this path."
        )

        response = self.do_upload(repository_filename="docs/example.png")
        self.assertContains(response, "Obrazek")
        self.assertEqual(Screenshot.objects.get(name="Obrazek").repository_filename, "")

    def test_upload_redirect_next(self) -> None:
        self.make_manager()
        next_url = "/projects/weblate/weblate/cs/translate/"
        with open(TEST_SCREENSHOT, "rb") as handle:
            response = self.client.post(
                reverse("screenshots", kwargs=self.kw_component),
                {
                    "image": handle,
                    "name": "Obrazek",
                    "translation": self.component.source_translation.pk,
                    "next": next_url,
                },
            )
        self.assertRedirects(response, next_url, fetch_redirect_response=False)
        self.assertEqual(Screenshot.objects.count(), 1)

    def test_upload_redirect_next_invalid(self) -> None:
        self.make_manager()
        with open(TEST_SCREENSHOT, "rb") as handle:
            response = self.client.post(
                reverse("screenshots", kwargs=self.kw_component),
                {
                    "image": handle,
                    "name": "Obrazek",
                    "translation": self.component.source_translation.pk,
                    "next": "https://evil.com/redirect",
                },
            )
        self.assertEqual(Screenshot.objects.count(), 1)
        screenshot = Screenshot.objects.get()
        self.assertRedirects(
            response, screenshot.get_absolute_url(), fetch_redirect_response=False
        )

    def test_upload_fail(self) -> None:
        self.make_manager()
        response = self.do_upload(name="")
        self.assertContains(response, "Could not upload screenshot")
        response = self.do_upload(image="")
        self.assertContains(response, "Could not upload screenshot")

    @override_settings(ALLOWED_ASSET_SIZE=1)
    def test_upload_too_big(self) -> None:
        self.make_manager()
        response = self.do_upload()
        self.assertContains(response, "Uploaded file is too big.")

    def test_upload_source(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.all()[0]
        response = self.do_upload(source=source.pk)
        self.assertContains(response, "Obrazek")
        self.assertEqual(Screenshot.objects.count(), 1)
        screenshot = Screenshot.objects.all()[0]
        self.assertEqual(screenshot.name, "Obrazek")
        self.assertEqual(screenshot.units.count(), 1)
        uploaded_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_UPLOADED,
            screenshot=screenshot,
        )
        self.assertEqual(uploaded_changes.count(), 1)
        self.assertEqual(uploaded_changes[0].user, self.user)
        added_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_ADDED,
            screenshot=screenshot,
            unit=source,
        )
        self.assertEqual(added_changes.count(), 1)
        self.assertEqual(added_changes[0].user, self.user)

    def test_upload_source_requires_edit_permission(self) -> None:
        self.make_language_scoped_user("en", "screenshot.add")
        source = self.component.source_translation.unit_set.all()[0]

        response = self.do_upload(source=source.pk)

        self.assertContains(response, "Obrazek")
        screenshot = Screenshot.objects.get()
        self.assertEqual(screenshot.units.count(), 0)
        self.assertFalse(
            Change.objects.filter(
                action=ActionEvents.SCREENSHOT_ADDED, screenshot=screenshot
            ).exists()
        )

    def test_upload_source_invalid(self) -> None:
        self.make_manager()
        response = self.do_upload(source="wrong")
        self.assertContains(response, "Obrazek")

    def test_edit(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        response = self.client.post(
            screenshot.get_absolute_url(), {"name": "Picture"}, follow=True
        )
        self.assertContains(response, "Picture")
        self.assertEqual(Screenshot.objects.all()[0].name, "Picture")

    def test_edit_without_repository_access_preserves_path(self) -> None:
        self.make_manager()
        original_path = "docs/example.png"
        self.do_upload(repository_filename=original_path)
        screenshot = Screenshot.objects.get(name="Obrazek")
        self.assertEqual(screenshot.repository_filename, original_path)
        self.make_language_scoped_user("en", "screenshot.edit")
        url = screenshot.get_absolute_url()

        response = self.client.get(url)
        field = html.fromstring(response.content).get_element_by_id(
            "id_repository_filename"
        )
        self.assertIn("disabled", field.attrib)
        self.assertEqual(field.get("value"), original_path)

        for extra_data in (
            {},
            {"repository_filename": "other.png"},
            {"repository_filename": ""},
        ):
            with self.subTest(extra_data=extra_data):
                screenshot.name = "Obrazek"
                screenshot.save(update_fields=["name"])
                response = self.client.post(url, {"name": "Picture", **extra_data})
                self.assertRedirects(response, url, fetch_redirect_response=False)
                screenshot.refresh_from_db()
                self.assertEqual(screenshot.name, "Picture")
                self.assertEqual(screenshot.repository_filename, original_path)

    def test_edit_with_repository_access_can_change_and_clear_path(self) -> None:
        self.make_manager()
        self.do_upload(repository_filename="docs/example.png")
        screenshot = Screenshot.objects.get(name="Obrazek")
        url = screenshot.get_absolute_url()

        for filename in ("other.png", ""):
            with self.subTest(filename=filename):
                response = self.client.post(
                    url, {"name": "Obrazek", "repository_filename": filename}
                )
                self.assertRedirects(response, url, fetch_redirect_response=False)
                screenshot.refresh_from_db()
                self.assertEqual(screenshot.repository_filename, filename)

    def test_detail_has_documentation_link(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        response = self.client.get(screenshot.get_absolute_url())
        self.assertContains(
            response, get_doc_url("admin/translating", "screenshots", user=self.user)
        )
        self.assertContains(response, "Add selected")
        self.assertContains(response, "Image text")
        self.assertContains(
            response,
            "Suggests source strings by recognizing text in this screenshot.",
        )
        self.assertContains(response, 'id="screenshots-search-form"')
        self.assertContains(
            response,
            f'data-href="{reverse("screenshot-js-search", kwargs={"pk": screenshot.pk})}"',
        )
        self.assertContains(response, '<textarea class="textarea form-control"')
        self.assertContains(response, 'name="q"')
        self.assertContains(response, 'aria-describedby="screenshots-search-help"')
        self.assertContains(
            response,
            "Use query syntax; boolean operators like",
        )
        self.assertContains(response, "<code>AND</code>")
        self.assertContains(
            response, get_doc_url("user/search", "search-boolean", user=self.user)
        )
        self.assertContains(response, 'id="screenshots-toggle-selection-search"')
        self.assertContains(response, 'id="screenshots-toggle-selection-ocr"')
        self.assertContains(response, 'id="paste-screenshot-btn"')
        form = html.fromstring(response.content).get_element_by_id(
            "screenshot-form-container"
        )
        self.assertEqual(
            len(form.xpath('.//input[@name="csrfmiddlewaretoken"]')),
            1,
        )

    @override_settings(ALLOWED_ASSET_SIZE=1)
    def test_edit_metadata_with_existing_oversized_image(self) -> None:
        self.make_manager()
        with open(TEST_SCREENSHOT, "rb") as handle:
            screenshot = Screenshot.objects.create(
                name="Obrazek",
                translation=self.component.source_translation,
                user=self.user,
            )
            screenshot.image.save("screenshot.png", File(handle))

        response = self.client.post(
            screenshot.get_absolute_url(), {"name": "Picture"}, follow=True
        )
        self.assertContains(response, "Picture")
        screenshot.refresh_from_db()
        self.assertEqual(screenshot.name, "Picture")

    def test_view(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get()
        image_data = Path(TEST_SCREENSHOT).read_bytes()
        view_url = screenshot.get_view_url()
        self.assertRegex(view_url, r"/view/\?v=[0-9a-f]{16}$")
        self.assertEqual(screenshot.get_view_url(), view_url)
        response = self.client.get(view_url)
        assert isinstance(response, StreamingHttpResponse)
        # Drain the stream on assertion failures as well, using test-client cleanup.
        self.addCleanup(list, response.streaming_content)
        # Admin can access this
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["content-type"], "image/png")
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        self.assertEqual(b"".join(response.streaming_content), image_data)
        self.assertTrue(response.closed)

        # Legacy unversioned URLs remain supported
        response = self.client.get(
            reverse("screenshot-view", kwargs={"pk": screenshot.pk})
        )
        assert isinstance(response, StreamingHttpResponse)
        self.addCleanup(list, response.streaming_content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["content-type"], "image/png")
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertEqual(b"".join(response.streaming_content), image_data)
        self.assertTrue(response.closed)

        # Private admin access
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        response = self.client.get(screenshot.get_view_url())
        assert isinstance(response, StreamingHttpResponse)
        self.addCleanup(list, response.streaming_content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["content-type"], "image/png")
        self.assertEqual(b"".join(response.streaming_content), image_data)
        self.assertTrue(response.closed)

        # User access
        self.user.groups.remove(Group.objects.get(name="Managers"))
        response = self.client.get(screenshot.get_view_url())
        assert isinstance(response, StreamingHttpResponse)
        self.addCleanup(list, response.streaming_content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["content-type"], "image/png")
        self.assertEqual(b"".join(response.streaming_content), image_data)
        self.assertTrue(response.closed)

        # Project privileges removed
        self.project.remove_user(self.user)
        response = self.client.get(screenshot.get_view_url())
        self.assertEqual(response.status_code, 404)

        # Anonymous access
        self.client.logout()
        response = self.client.get(screenshot.get_view_url())
        self.assertEqual(response.status_code, 404)

        # Anonymous access to public
        self.project.access_control = Project.ACCESS_PUBLIC
        self.project.save()
        response = self.client.get(screenshot.get_view_url())
        assert isinstance(response, StreamingHttpResponse)
        self.addCleanup(list, response.streaming_content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["content-type"], "image/png")
        self.assertEqual(b"".join(response.streaming_content), image_data)
        self.assertTrue(response.closed)

    def test_view_uses_image_content_type(self) -> None:
        self.make_manager()
        screenshot = Screenshot.objects.create(
            name="Polyglot", translation=self.component.source_translation
        )
        with open(TEST_SCREENSHOT, "rb") as handle:
            screenshot.image.save("polyglot.html", File(handle))

        response = self.client.get(screenshot.get_view_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["content-type"], "image/png")
        response.close()

    def test_private_screenshot_actions_hidden(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get()
        source = self.component.source_translation.unit_set.all()[0]

        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        self.user.groups.remove(Group.objects.get(name="Managers"))
        self.project.remove_user(self.user)

        response = self.client.get(screenshot.get_absolute_url())
        self.assertEqual(response.status_code, 404)

        response = self.client.get(screenshot.get_view_url())
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("screenshot-delete", kwargs={"pk": screenshot.pk})
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("screenshot-js-search", kwargs={"pk": screenshot.pk}),
            {"q": "hello"},
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {"source": source.pk},
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            reverse("screenshot-js-get", kwargs={"pk": screenshot.pk})
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("screenshot-remove-source", kwargs={"pk": screenshot.pk}),
            {"source": source.pk},
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_delete(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        response = self.client.post(
            reverse("screenshot-delete", kwargs={"pk": screenshot.pk})
        )
        self.assertEqual(Screenshot.objects.count(), 0)
        self.assertRedirects(response, reverse("screenshots", kwargs=self.kw_component))

    def test_delete_redirect_next(self) -> None:
        self.make_manager()
        self.do_upload(name="Unassigned")
        screenshot = Screenshot.objects.get()
        url = reverse("screenshots", kwargs=self.kw_component)
        next_url = f"{url}?q=NOT+has%3Astring"

        response = self.client.get(next_url)

        self.assertContains(response, f'value="{next_url}"')

        response = self.client.post(
            reverse("screenshot-delete", kwargs={"pk": screenshot.pk}),
            {"next": next_url},
        )

        self.assertEqual(Screenshot.objects.count(), 0)
        self.assertRedirects(response, next_url, fetch_redirect_response=False)

    def test_delete_redirect_next_strips_page(self) -> None:
        self.make_manager()
        Screenshot.objects.bulk_create(
            Screenshot(
                image="screenshots/screenshot.png",
                name=f"Unassigned {index:02d}",
                translation=self.component.source_translation,
                user=self.user,
            )
            for index in range(49)
        )
        url = reverse("screenshots", kwargs=self.kw_component)
        next_url = f"{url}?q=NOT+has%3Astring&sort_by=-timestamp&page=2"
        expected_url = f"{url}?q=NOT+has%3Astring&sort_by=-timestamp"

        response = self.client.get(next_url)

        self.assertContains(response, f'value="{expected_url.replace("&", "&amp;")}"')
        self.assertEqual(len(response.context["object_list"]), 1)
        screenshot = response.context["object_list"][0]

        response = self.client.post(
            reverse("screenshot-delete", kwargs={"pk": screenshot.pk}),
            {"next": expected_url},
        )

        self.assertEqual(Screenshot.objects.count(), 48)
        self.assertRedirects(response, expected_url)

    def test_delete_redirect_next_invalid(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get()
        response = self.client.post(
            reverse("screenshot-delete", kwargs={"pk": screenshot.pk}),
            {"next": "https://evil.com/redirect"},
        )
        self.assertEqual(Screenshot.objects.count(), 0)
        self.assertRedirects(response, reverse("screenshots", kwargs=self.kw_component))

    def extract_pk(self, data):
        return int(data.split('data-pk="')[1].split('"')[0])

    def test_async_source_changes_use_screenshot_owner(self) -> None:
        screenshot = Screenshot.objects.create(
            name="Owner",
            translation=self.component.source_translation,
            user=self.user,
        )
        unit = self.component.source_translation.unit_set.first()
        if unit is None:
            self.fail("Expected a source unit")

        async def update_sources() -> None:
            async_screenshot = await Screenshot.objects.aget(pk=screenshot.pk)
            await async_screenshot.add_units_async([unit])
            await async_screenshot.aremove_unit(unit)

        async_to_sync(update_sources)()

        changes = Change.objects.filter(screenshot=screenshot).order_by("pk")
        self.assertEqual(
            list(changes.values_list("action", "user_id")),
            [
                (ActionEvents.SCREENSHOT_ADDED, self.user.pk),
                (ActionEvents.SCREENSHOT_REMOVED, self.user.pk),
            ],
        )
        self.assertFalse(screenshot.units.filter(pk=unit.pk).exists())

    def test_source_manipulations(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]

        # Search for string
        response = self.client.post(
            reverse("screenshot-js-search", kwargs={"pk": screenshot.pk}),
            {"q": "hello"},
        )
        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertIn('class="add-string', data["results"])
        self.assertIn("screenshot-source-select", data["results"])
        self.assertIn("screenshots-toggle-selection", data["results"])

        source_pk = self.extract_pk(data["results"])

        self.assertEqual(
            source_pk,
            self.component.source_translation.unit_set.search("hello").get().pk,
        )

        # Add found string
        self.async_client.force_login(self.user)
        async_response = async_to_sync(self.async_client.post)(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {"source": source_pk},
        )
        data = async_response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertEqual(data["status"], True)
        self.assertEqual(screenshot.units.count(), 1)
        added_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_ADDED,
            screenshot=screenshot,
            unit_id=source_pk,
        )
        self.assertEqual(added_changes.count(), 1)
        self.assertEqual(added_changes[0].user, self.user)

        # Updated listing
        response = self.client.get(
            reverse("screenshot-js-get", kwargs={"pk": screenshot.pk})
        )
        self.assertContains(response, "Hello")
        # Rows are identified so that JavaScript can keep their order
        self.assertContains(response, f'data-unit-id="{source_pk}"')

        # Remove added string
        async_to_sync(self.async_client.post)(
            reverse("screenshot-remove-source", kwargs={"pk": screenshot.pk}),
            {"source": source_pk},
        )
        self.assertEqual(screenshot.units.count(), 0)
        removed_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_REMOVED,
            screenshot=screenshot,
            unit_id=source_pk,
        )
        self.assertEqual(removed_changes.count(), 1)
        self.assertEqual(removed_changes[0].user, self.user)

    def test_source_remove_ajax(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        source = self.component.source_translation.unit_set.search("hello").get()
        screenshot.add_unit(source, self.user)
        self.assertEqual(screenshot.units.count(), 1)
        self.async_client.force_login(self.user)
        url = reverse("screenshot-remove-source", kwargs={"pk": screenshot.pk})

        # Invalid unit is reported as JSON instead of a redirect
        response = async_to_sync(self.async_client.post)(
            url,
            {"source": "invalid"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data["status"], False)
        self.assertEqual(data["error"], "Invalid unit.")
        self.assertEqual(screenshot.units.count(), 1)

        # Successful removal does not redirect, the page keeps remaining rows
        response = async_to_sync(self.async_client.post)(
            url,
            {"source": source.pk},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertEqual(data["status"], True)
        self.assertEqual(screenshot.units.count(), 0)
        removed_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_REMOVED,
            screenshot=screenshot,
            unit_id=source.pk,
        )
        self.assertEqual(removed_changes.count(), 1)
        self.assertEqual(removed_changes[0].user, self.user)

    def test_source_manipulations_language_scope(self) -> None:
        english = self.get_translation("en")
        english_unit = self.get_unit(language="en")
        assigned = Screenshot.objects.create(name="Assigned", translation=english)
        assigned.units.add(english_unit)
        unassigned = Screenshot.objects.create(name="Unassigned", translation=english)
        self.make_language_scoped_user("cs", "screenshot.edit")

        denied_requests = (
            self.client.get(reverse("screenshot-js-get", kwargs={"pk": assigned.pk})),
            self.client.post(
                reverse("screenshot-js-search", kwargs={"pk": assigned.pk}),
                {"q": "hello"},
            ),
            self.client.post(reverse("screenshot-js-ocr", kwargs={"pk": assigned.pk})),
            self.client.post(
                reverse("screenshot-js-add", kwargs={"pk": unassigned.pk}),
                {"source": english_unit.pk},
            ),
            self.client.post(
                reverse("screenshot-remove-source", kwargs={"pk": assigned.pk}),
                {"source": english_unit.pk},
            ),
        )
        self.assertTrue(
            all(response.status_code == 403 for response in denied_requests)
        )
        self.assertEqual(list(assigned.units.all()), [english_unit])
        self.assertFalse(unassigned.units.exists())
        self.assertFalse(
            Change.objects.filter(screenshot__in=(assigned, unassigned)).exists()
        )

        czech = self.get_translation("cs")
        czech_unit = self.get_unit(language="cs")
        screenshot = Screenshot.objects.create(name="Czech", translation=czech)
        response = self.client.post(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {"source": czech_unit.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(screenshot.units.all()), [czech_unit])

        response = self.client.post(
            reverse("screenshot-remove-source", kwargs={"pk": screenshot.pk}),
            {"source": czech_unit.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(screenshot.units.exists())

    def test_language_scoped_controls(self) -> None:
        english = Screenshot.objects.create(
            name="English", translation=self.get_translation("en")
        )
        czech = Screenshot.objects.create(
            name="Czech", translation=self.get_translation("cs")
        )
        self.make_language_scoped_user("cs", "screenshot.edit", "screenshot.delete")
        english_delete_url = reverse("screenshot-delete", kwargs={"pk": english.pk})
        czech_delete_url = reverse("screenshot-delete", kwargs={"pk": czech.pk})

        response = self.client.get(english.get_absolute_url())
        self.assertNotContains(response, 'id="screenshot-add-form"')
        self.assertNotContains(response, 'id="screenshot-form-container"')
        self.assertNotContains(response, f'action="{english_delete_url}"')

        response = self.client.get(czech.get_absolute_url())
        self.assertContains(response, 'id="screenshot-add-form"')
        self.assertContains(response, 'id="screenshot-form-container"')
        self.assertContains(response, f'action="{czech_delete_url}"')

        response = self.client.get(reverse("screenshots", kwargs=self.kw_component))
        document = html.fromstring(response.content)
        cards = {
            card.xpath("string(.//h3/a)").strip(): card
            for card in document.xpath("//article")
        }
        self.assertFalse(
            cards["English"].xpath('.//div[contains(@class, "card-footer")]')
        )
        self.assertTrue(cards["Czech"].xpath('.//div[contains(@class, "card-footer")]'))

    def test_source_bulk_manipulations(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        source_units = list(
            self.component.source_translation.unit_set.order_by("pk")[:2]
        )
        source_ids = [unit.pk for unit in source_units]
        screenshot.units.add(source_units[0])

        response = self.client.post(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {
                "source": [
                    source_units[0].pk,
                    source_units[1].pk,
                    source_units[1].pk,
                    "invalid",
                    999999,
                ]
            },
        )

        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertEqual(data["status"], True)
        self.assertEqual(data["added"], 1)
        self.assertEqual(data["skipped"], 2)
        self.assertEqual(data["invalid"], 2)
        self.assertCountEqual(screenshot.units.values_list("pk", flat=True), source_ids)
        added_changes = Change.objects.filter(
            action=ActionEvents.SCREENSHOT_ADDED,
            screenshot=screenshot,
            unit=source_units[1],
        )
        self.assertEqual(added_changes.count(), 1)
        self.assertEqual(added_changes[0].user, self.user)
        self.assertFalse(
            Change.objects.filter(
                action=ActionEvents.SCREENSHOT_ADDED,
                screenshot=screenshot,
                unit=source_units[0],
            ).exists()
        )

    def test_source_bulk_invalid(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]

        response = self.client.post(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {"source": ["invalid", 999999]},
        )

        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertEqual(data["status"], False)
        self.assertEqual(data["added"], 0)
        self.assertEqual(data["skipped"], 0)
        self.assertEqual(data["invalid"], 2)
        self.assertEqual(screenshot.units.count(), 0)

    def test_source_bulk_updates_alerts_once(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        source_units = list(
            self.component.source_translation.unit_set.order_by("pk")[:2]
        )

        with patch("weblate.screenshots.models.update_alerts") as update_alerts:
            response = self.client.post(
                reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
                {"source": [unit.pk for unit in source_units]},
            )

        self.assertEqual(response.json()["added"], 2)
        update_alerts.assert_called_once_with(
            self.component,
            alerts={"MissingScreenshots", "UnusedScreenshot"},
        )

    def test_source_bulk_denied(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.all()[0]
        source = self.component.source_translation.unit_set.all()[0]
        self.user.groups.remove(Group.objects.get(name="Managers"))
        self.project.remove_user(self.user)

        response = self.client.post(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {"source": [source.pk]},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(screenshot.units.count(), 0)

    def test_list_coverage_summary(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.all()[0]
        self.do_upload(source=source.pk)

        response = self.client.get(reverse("screenshots", kwargs=self.kw_component))

        self.assertContains(response, "Unassigned screenshots")
        self.assertContains(response, "Source strings with screenshots")
        self.assertContains(response, "Source strings without screenshots")
        self.assertContains(
            response,
            f"{reverse('screenshots', kwargs=self.kw_component)}?q=NOT+has%3Astring",
        )
        self.assertContains(response, "?q=has%3Astring")
        self.assertContains(response, "?q=has%3Ascreenshot")
        self.assertContains(response, "?q=NOT%20has%3Ascreenshot")

    def test_list_unassigned_filter(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.all()[0]
        self.do_upload(name="Assigned", source=source.pk)
        self.do_upload(name="Unassigned")

        response = self.client.get(
            reverse("screenshots", kwargs=self.kw_component), {"assigned": "0"}
        )

        self.assertContains(response, "Unassigned")
        self.assertContains(response, "All screenshots")
        self.assertContains(response, 'value="NOT has:string"')
        self.assertContains(response, reverse("screenshots", kwargs=self.kw_component))
        self.assertNotContains(response, "Assigned</a>")

    def test_list_search(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.search("hello").get()
        self.do_upload(
            name="Assigned login",
            source=source.pk,
            repository_filename="fastlane/login.png",
        )
        self.do_upload(name="Unassigned help")

        url = reverse("screenshots", kwargs=self.kw_component)

        response = self.client.get(url, {"q": "login"})
        self.assertContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "hello"})
        self.assertNotContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "fastlane"})
        self.assertNotContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "has:string"})
        self.assertContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "NOT has:string"})
        self.assertContains(response, "Unassigned help")
        self.assertNotContains(response, "Assigned login")

        response = self.client.get(url, {"q": "path:fastlane"})
        self.assertContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "repository:fastlane"})
        self.assertContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "string:hello"})
        self.assertContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

        response = self.client.get(url, {"q": "strings:1"})
        self.assertContains(response, "Assigned login")
        self.assertNotContains(response, "Unassigned help")

    def test_assigned_search_counts_all_units_without_duplicate_join(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.search("hello").get()
        other = (
            self.component.source_translation.unit_set.exclude(pk=source.pk)
            .order_by("pk")
            .first()
        )
        assert other is not None
        self.do_upload(name="Assigned", source=source.pk)
        screenshot = Screenshot.objects.get(name="Assigned")
        screenshot.units.add(other)

        response = self.client.get(
            reverse("screenshots", kwargs=self.kw_component), {"q": "has:string"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["object_list"][0].strings_count, 2)
        query = str(response.context["paginator"].object_list.query)
        self.assertEqual(query.count('JOIN "screenshots_screenshot_units"'), 1)

        response = self.client.get(
            reverse("screenshots", kwargs=self.kw_component),
            {"q": "has:string AND strings:2"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["object_list"][0].pk, screenshot.pk)
        query = str(response.context["paginator"].object_list.query)
        self.assertEqual(query.count('JOIN "screenshots_screenshot_units"'), 1)

    def test_list_search_invalid(self) -> None:
        self.make_manager()
        response = self.client.get(
            reverse("screenshots", kwargs=self.kw_component),
            {"q": "state:translated"},
        )

        self.assertContains(response, "Could not parse query string")

    def test_list_search_invalid_regex_on_non_text_fields(self) -> None:
        self.make_manager()
        url = reverse("screenshots", kwargs=self.kw_component)

        for query in ('id:r"foo"', 'strings:r"foo"', 'timestamp:r"foo"'):
            with self.subTest(query=query):
                response = self.client.get(url, {"q": query})
                self.assertContains(response, "Could not parse query string")

    def test_list_search_takes_precedence_over_legacy_unassigned_filter(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.all()[0]
        self.do_upload(name="Assigned", source=source.pk)
        self.do_upload(name="Unassigned")

        response = self.client.get(
            reverse("screenshots", kwargs=self.kw_component),
            {"assigned": "0", "q": "name:=Assigned"},
        )

        self.assertContains(response, "Assigned")
        self.assertNotContains(response, "Unassigned</a>")

    def test_list_queries_do_not_scale_with_screenshots(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.all()[0]
        url = reverse("screenshots", kwargs=self.kw_component)

        def render_query_count() -> tuple[int, list[str]]:
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            return len(queries), [query["sql"] for query in queries]

        self.do_upload(name="Screenshot 0", source=source.pk)
        baseline_count, _baseline_queries = render_query_count()

        for index in range(1, 5):
            self.do_upload(name=f"Screenshot {index}", source=source.pk)

        query_count, queries = render_query_count()

        self.assertEqual(query_count, baseline_count, queries)

    def test_ocr_backend(self) -> None:
        # Extract strings
        with (
            Image.open(TEST_SCREENSHOT) as image,
            get_tesseract(Language.objects.get(code="en")) as api,
        ):
            result, _ = ocr_get_lines(
                api, image=image, filename=TEST_SCREENSHOT, resolution=72
            )

        matches = [
            match
            for line in result
            for match, _, _ in process.extract(
                line["text"],
                ["Hello, world!\n"],
                scorer=fuzz.QRatio,
                score_cutoff=90,
                limit=3,
            )
        ]

        self.assertTrue(
            matches, f"Could not find string in tesseract results: {result}"
        )

    def test_ocr_caps_cached_text_length(self) -> None:
        api = MagicMock()
        word = MagicMock()
        word.IsAtBeginningOf.return_value = True
        word.GetUTF8Text.return_value = "x" * (OCR_TEXT_LENGTH_LIMIT + 100)
        with patch("tesserocr.iterate_level", return_value=[word]):
            lines, _ = ocr_get_lines(
                api,
                image=Image.new("RGB", (2, 2)),
                filename="test.png",
                resolution=72,
            )
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(lines[0]["text"]), OCR_TEXT_LENGTH_LIMIT)
        self.assertEqual(len(lines[0]["words"][0]["text"]), OCR_TEXT_LENGTH_LIMIT)

    def test_ocr_marks_truncated_lines(self) -> None:
        api = MagicMock()
        word = MagicMock()
        word.IsAtBeginningOf.return_value = True
        word.GetUTF8Text.return_value = "test"
        with patch(
            "tesserocr.iterate_level", return_value=[word] * (OCR_LINE_LIMIT + 1)
        ):
            lines, truncated = ocr_get_lines(
                api,
                image=Image.new("RGB", (2, 2)),
                filename="test.png",
                resolution=72,
            )
        self.assertEqual(len(lines), OCR_LINE_LIMIT)
        self.assertTrue(truncated)

    def run_ocr(self, screenshot: Screenshot) -> ScreenshotOCR:
        cache = ensure_ocr(screenshot.pk)
        recognize_screenshot.run(screenshot.pk, str(cache.generation))
        cache.refresh_from_db()
        return cache

    def test_ocr(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        cache = self.run_ocr(screenshot)
        assert cache.data is not None
        self.assertEqual(
            [result["resolution"] for result in cache.data["passes"]], [72, 300]
        )
        self.assertTrue(
            any(
                line["words"]
                for result in cache.data["passes"]
                for line in result["lines"]
            )
        )
        for result in cache.data["passes"]:
            for line in result["lines"]:
                for item in (line, *line["words"]):
                    if item["box"] is not None:
                        left, top, right, bottom = item["box"]
                        self.assertLessEqual(0, left)
                        self.assertLess(left, right)
                        self.assertLessEqual(right, cache.data["width"])
                        self.assertLessEqual(0, top)
                        self.assertLess(top, bottom)
                        self.assertLessEqual(bottom, cache.data["height"])
        with patch("weblate.screenshots.tasks.get_tesseract") as recognizer:
            response = self.client.post(
                reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
            )
        recognizer.assert_not_called()
        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertGreater(data["count"], 0)
        self.assertIn('class="add-string', data["results"])

    def test_ocr_pending(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        url = reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        with patch("weblate.screenshots.ocr.publish_ocr") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                first = self.client.post(url).json()
            with self.captureOnCommitCallbacks(execute=True):
                second = self.client.post(url).json()
        self.assertTrue(first["pending"])
        self.assertEqual(first["count"], 0)
        self.assertEqual(first["task_url"], second["task_url"])
        publish.assert_called_once()

    def test_ocr_queue_failure(self) -> None:
        self.make_manager()
        with (
            patch(
                "weblate.screenshots.tasks.recognize_screenshot.apply_async",
                side_effect=RuntimeError("broker unavailable"),
            ),
            self.assertLogs("weblate", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        self.assertEqual(
            ScreenshotOCR.objects.get(screenshot=screenshot).error, "failed"
        )
        response = self.client.post(
            reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        )
        self.assertEqual(response.json()["responseCode"], 503)

    def test_ocr_retry_after_worker_termination(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        url = reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        with patch("weblate.screenshots.ocr.publish_ocr") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                first = self.client.post(url).json()
            original = ScreenshotOCR.objects.get(screenshot=screenshot)
            # A killed worker cannot persist either a result or an error.
            self.assertIsNone(original.data)
            self.assertEqual(original.error, "")
            with self.captureOnCommitCallbacks(execute=True):
                retried = self.client.post(url, {"retry": "1"}).json()
            current = ScreenshotOCR.objects.get(screenshot=screenshot)
            self.assertTrue(retried["pending"])
            self.assertNotEqual(retried["task_url"], first["task_url"])
            self.assertNotEqual(current.generation, original.generation)
            with self.captureOnCommitCallbacks(execute=True):
                pending = self.client.post(url).json()
            self.assertEqual(pending["task_url"], retried["task_url"])
        self.assertEqual(publish.call_count, 2)
        self.assertEqual(
            recognize_screenshot.run(screenshot.pk, str(original.generation)),
            {"status": "obsolete"},
        )
        with (
            patch("weblate.screenshots.tasks.get_tesseract"),
            patch("weblate.screenshots.tasks.ocr_get_lines", return_value=([], False)),
        ):
            self.assertEqual(
                recognize_screenshot.run(screenshot.pk, str(current.generation)),
                {"status": "completed"},
            )
        self.assertNotIn("pending", self.client.post(url).json())

    def test_ocr_truncated_image(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        with (
            patch(
                "weblate.screenshots.tasks.Image.open",
                side_effect=OSError("truncated image"),
            ),
            patch("weblate.screenshots.tasks.get_tesseract") as recognizer,
            self.assertLogs("weblate", level="ERROR"),
        ):
            cache = self.run_ocr(screenshot)
        self.assertEqual(cache.error, "failed")
        recognizer.assert_not_called()
        response = self.client.post(
            reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        )
        self.assertEqual(response.json()["responseCode"], 503)

    def test_ocr_retry_discards_running_worker_result(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        original = ensure_ocr(screenshot.pk)

        def retry_recognition(*args, **kwargs):
            ensure_ocr(screenshot.pk, retry=True)
            return [], False

        with (
            patch("weblate.screenshots.tasks.get_tesseract"),
            patch(
                "weblate.screenshots.tasks.ocr_get_lines",
                side_effect=retry_recognition,
            ),
        ):
            result = recognize_screenshot.run(screenshot.pk, str(original.generation))
        self.assertEqual(result, {"status": "obsolete"})
        current = ScreenshotOCR.objects.get(screenshot=screenshot)
        self.assertNotEqual(current.generation, original.generation)
        self.assertIsNone(current.data)
        self.assertEqual(current.error, "")

    def test_ocr_tesseract_error(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        with (
            patch(
                "weblate.screenshots.tasks.get_tesseract",
                side_effect=OSError("No space left on device"),
            ),
            self.assertLogs("weblate", level="ERROR"),
        ):
            cache = self.run_ocr(screenshot)
        self.assertEqual(cache.error, "failed")

    def test_ocr_tesseract_download_error(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        with (
            patch(
                "weblate.screenshots.tasks.get_tesseract",
                side_effect=httpx2.TimeoutException("timed out"),
            ),
            self.assertLogs("weblate", level="WARNING"),
        ):
            cache = self.run_ocr(screenshot)
        self.assertEqual(cache.error, "download")
        data = self.client.post(
            reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        ).json()
        self.assertEqual(data["responseCode"], 503)
        self.assertEqual(
            data["error"],
            "Text recognition data could not be downloaded. Please try again later.",
        )

    def test_ocr_empty_cache(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        with (
            patch("weblate.screenshots.tasks.get_tesseract"),
            patch("weblate.screenshots.tasks.ocr_get_lines", return_value=([], False)),
        ):
            cache = self.run_ocr(screenshot)
        self.assertEqual(cache.error, "")
        with patch("weblate.screenshots.ocr.publish_ocr") as publish:
            for payload in ({}, {"retry": "1"}):
                with self.subTest(payload=payload):
                    data = self.client.post(
                        reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk}),
                        payload,
                    ).json()
                    self.assertEqual(data["count"], 0)
                    self.assertNotIn("pending", data)
        publish.assert_not_called()

    def test_ocr_signature_invalidation(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        with (
            patch("weblate.screenshots.tasks.get_tesseract"),
            patch("weblate.screenshots.tasks.ocr_get_lines", return_value=([], False)),
        ):
            cache = self.run_ocr(screenshot)
        for target, value in (
            ("weblate.screenshots.ocr.OCR_ALGORITHM_VERSION", 99),
            ("tesserocr.__version__", "new wrapper"),
            ("tesserocr.tesseract_version", lambda: "new engine"),
        ):
            with self.subTest(target=target), patch(target, value):
                refreshed = ensure_ocr(screenshot.pk)
                self.assertNotEqual(refreshed.generation, cache.generation)
                self.assertIsNone(refreshed.data)
                self.assertNotEqual(refreshed.signature, cache.signature)
        screenshot.translation = self.component.translation_set.get(language_code="cs")
        screenshot.save(update_fields=["translation"])
        self.assertEqual(ensure_ocr(screenshot.pk).signature["language"], "ces")

    def test_ocr_replacement_and_metadata(self) -> None:
        self.make_manager()
        with patch("weblate.screenshots.ocr.publish_ocr") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                self.do_upload()
            publish.assert_called_once()
            screenshot = Screenshot.objects.get(name="Obrazek")
            old = ensure_ocr(screenshot.pk)
            publish.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                screenshot.name = "Renamed"
                screenshot.save(update_fields=["name"])
            publish.assert_not_called()
            self.assertEqual(ensure_ocr(screenshot.pk).generation, old.generation)
            with self.captureOnCommitCallbacks(execute=True):
                screenshot.image = ContentFile(
                    Path(TEST_SCREENSHOT).read_bytes(), name="replacement.png"
                )
                screenshot.save(update_fields=["image"])
            publish.assert_called_once()
        self.assertNotEqual(ensure_ocr(screenshot.pk).generation, old.generation)
        self.assertEqual(
            recognize_screenshot.run(screenshot.pk, str(old.generation)),
            {"status": "obsolete"},
        )

    def test_ocr_rollback_does_not_publish(self) -> None:
        self.make_manager()
        with (
            patch("weblate.screenshots.ocr.publish_ocr") as publish,
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            self.do_upload()
            transaction.set_rollback(True)
        publish.assert_not_called()
        self.assertFalse(Screenshot.objects.filter(name="Obrazek").exists())

    def test_ocr_worker_discards_replaced_image(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        cache = ensure_ocr(screenshot.pk)

        def replace_image(*args, **kwargs):
            screenshot.image = ContentFile(
                Path(TEST_SCREENSHOT).read_bytes(), name="new.png"
            )
            screenshot.save(update_fields=["image"])
            return [], False

        with (
            patch("weblate.screenshots.tasks.get_tesseract"),
            patch("weblate.screenshots.tasks.ocr_get_lines", side_effect=replace_image),
        ):
            result = recognize_screenshot.run(screenshot.pk, str(cache.generation))
        self.assertEqual(result, {"status": "obsolete"})
        self.assertFalse(
            ScreenshotOCR.objects.filter(
                screenshot=screenshot, generation=cache.generation
            ).exists()
        )

    def test_ocr_deleted_screenshot(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        cache = ensure_ocr(screenshot.pk)
        pk = screenshot.pk
        screenshot.delete()
        self.assertEqual(
            recognize_screenshot.run(pk, str(cache.generation)), {"status": "obsolete"}
        )

    def test_ocr_retry_and_expired_pending(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        cache = ensure_ocr(screenshot.pk)
        ScreenshotOCR.objects.filter(pk=cache.pk).update(error="download")
        failed = ensure_ocr(screenshot.pk)
        self.assertEqual(failed.generation, cache.generation)
        retry = ensure_ocr(screenshot.pk, retry=True)
        self.assertNotEqual(retry.generation, cache.generation)
        self.assertEqual(retry.error, "")
        ScreenshotOCR.objects.filter(pk=cache.pk).update(
            requested_at=timezone.now() - timedelta(minutes=31)
        )
        expired = ensure_ocr(screenshot.pk)
        self.assertNotEqual(expired.generation, retry.generation)

    def test_ocr_matches_current_strings(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        source = screenshot.translation.unit_set.get(source="Hello, world!\n")
        cache = ensure_ocr(screenshot.pk)
        ScreenshotOCR.objects.filter(pk=cache.pk).update(
            data={"passes": [{"lines": [{"text": source.source}]}]}
        )
        url = reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        self.assertEqual(self.client.post(url).json()["count"], 1)
        screenshot.add_unit(source, self.user)
        self.assertEqual(self.client.post(url).json()["count"], 0)
        screenshot.remove_unit(source, self.user)
        source.source = "Completely different text"
        source.save(update_fields=["source"])
        self.assertEqual(self.client.post(url).json()["count"], 0)
        self.assertEqual(ensure_ocr(screenshot.pk).generation, cache.generation)

    def test_ocr_fuzzy_match(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        cache = ensure_ocr(screenshot.pk)
        ScreenshotOCR.objects.filter(pk=cache.pk).update(
            data={"passes": [{"lines": [{"text": "Hello, wor1d!\n"}]}]}
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT show_limit()")
            previous_similarity = cursor.fetchone()[0]
        try:
            adjust_similarity_threshold(0.98, alias="default")
            response = self.client.post(
                reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
            ).json()
            with connection.cursor() as cursor:
                cursor.execute("SELECT show_limit()")
                self.assertAlmostEqual(cursor.fetchone()[0], 0.3)
        finally:
            adjust_similarity_threshold(previous_similarity, alias="default")
        self.assertEqual(response["count"], 1)

    def test_ocr_excludes_assigned_units_before_result_limit(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        units = list(
            screenshot.translation.unit_set.filter(
                source__in=["Hello, world!\n", "Thank you for using Weblate."]
            ).order_by("pk")
        )
        self.assertEqual(len(units), 2)
        cache = ensure_ocr(screenshot.pk)
        ScreenshotOCR.objects.filter(pk=cache.pk).update(
            data={"passes": [{"lines": [{"text": unit.source} for unit in units]}]}
        )
        screenshot.add_unit(units[0], self.user)
        with patch("weblate.screenshots.views.OCR_MATCH_RESULT_LIMIT", 1):
            response = self.client.post(
                reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
            ).json()
        self.assertEqual(response["count"], 1)
        self.assertEqual(self.extract_pk(response["results"]), units[1].pk)

    def test_ocr_reports_truncated_unit_results(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        source = screenshot.translation.unit_set.get(source="Hello, world!\n")
        duplicates = [
            Unit(
                translation=screenshot.translation,
                id_hash=calculate_hash(source.source, context),
                source=source.source,
                target=source.target,
                context=context,
                position=source.position + 100 + index,
            )
            for index, context in enumerate(("another context", "third context"))
        ]
        Unit.objects.bulk_create(duplicates)
        for duplicate in duplicates:
            duplicate.source_unit = duplicate
        Unit.objects.bulk_update(duplicates, ["source_unit"])
        cache = ensure_ocr(screenshot.pk)
        ScreenshotOCR.objects.filter(pk=cache.pk).update(
            data={"passes": [{"lines": [{"text": source.source}]}]}
        )
        with patch("weblate.screenshots.views.OCR_MATCH_RESULT_LIMIT", 2):
            response = self.client.post(
                reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
            ).json()
        self.assertEqual(response["count"], 2)
        self.assertIn("incomplete", response)

    def test_ocr_truncated_cache_reports_partial_results(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        source = screenshot.translation.unit_set.get(source="Hello, world!\n")
        lines: list[OCRLine] = [{"text": source.source, "box": None, "words": []}]
        with (
            patch("weblate.screenshots.tasks.get_tesseract"),
            patch(
                "weblate.screenshots.tasks.ocr_get_lines",
                return_value=(lines, True),
            ),
        ):
            cache = self.run_ocr(screenshot)
        assert cache.data is not None
        self.assertTrue(all(result["truncated"] for result in cache.data["passes"]))
        response = self.client.post(
            reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        ).json()
        self.assertEqual(response["count"], 1)
        self.assertIn("incomplete", response)

    def test_ocr_limits_cached_parts(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        source = screenshot.translation.unit_set.get(source="Hello, world!\n")
        cache = ensure_ocr(screenshot.pk)
        ScreenshotOCR.objects.filter(pk=cache.pk).update(
            data={
                "passes": [
                    {"lines": [{"text": source.source}]},
                    {
                        "lines": [
                            {
                                "text": f"unmatched text {index} "
                                + " ".join(f"word{index}_{word}" for word in range(20))
                            }
                            for index in range(165)
                        ]
                    },
                ]
            }
        )
        response = self.client.post(
            reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        ).json()
        self.assertEqual(response["responseCode"], 200)
        self.assertEqual(response["count"], 1)
        self.assertIn("incomplete", response)
        data = ScreenshotOCR.objects.get(pk=cache.pk).data
        assert data is not None
        parts = list(ocr_match_parts(data))
        self.assertEqual(len(parts), OCR_MATCH_PART_LIMIT)
        self.assertIn(data["passes"][1]["lines"][-1]["text"], parts)

    @override_settings(RATELIMIT_OCR_ATTEMPTS=1)
    def test_ocr_rate_limit(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        url = reverse("screenshot-js-ocr", kwargs={"pk": screenshot.pk})
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 429)

    def test_ocr_task_access(self) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get(name="Obrazek")
        cache = ensure_ocr(screenshot.pk)
        metadata = get_task_metadata(str(cache.task_id))
        assert metadata is not None
        self.assertEqual(metadata["translation_id"], screenshot.translation_id)
        self.assertFalse(metadata["cancellable"])
        delete_task_metadata(str(cache.task_id))
        self.assertIsNone(get_task_metadata(str(cache.task_id)))
        self.assertEqual(ensure_ocr(screenshot.pk).task_id, cache.task_id)
        self.assertIsNotNone(get_task_metadata(str(cache.task_id)))
        task_url = reverse("api:task-detail", kwargs={"pk": cache.task_id})
        with patch("weblate.api.views.AsyncResult") as result:
            result.return_value.result = {"status": "completed"}
            result.return_value.ready.return_value = True
            result.return_value.id = str(cache.task_id)
            result.return_value.state = "SUCCESS"
            self.assertEqual(self.client.get(task_url).status_code, 200)
            self.component.project.access_control = Project.ACCESS_PRIVATE
            self.component.project.save()
            self.user.groups.clear()
            self.project.remove_user(self.user)
            self.user.clear_permissions_cache()
            self.assertEqual(self.client.get(task_url).status_code, 404)

    def test_translation_manipulations(self) -> None:
        self.make_manager()
        translation = self.component.translation_set.get(language_code="cs")
        self.do_upload(translation=translation.pk)
        screenshot = Screenshot.objects.all()[0]

        # Search for string
        response = self.client.post(
            reverse("screenshot-js-search", kwargs={"pk": screenshot.pk}),
            {"q": "hello"},
        )
        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertIn('class="add-string', data["results"])

        source_pk = self.extract_pk(data["results"])
        self.assertEqual(source_pk, translation.unit_set.search("hello").get().pk)

        # Add found string
        response = self.client.post(
            reverse("screenshot-js-add", kwargs={"pk": screenshot.pk}),
            {"source": source_pk},
        )
        data = response.json()
        self.assertEqual(data["responseCode"], 200)
        self.assertEqual(data["status"], True)
        self.assertEqual(screenshot.units.count(), 1)

        # Updated listing
        response = self.client.get(
            reverse("screenshot-js-get", kwargs={"pk": screenshot.pk})
        )
        self.assertContains(response, "Hello")

        # Remove added string
        self.client.post(
            reverse("screenshot-remove-source", kwargs={"pk": screenshot.pk}),
            {"source": source_pk},
        )
        self.assertEqual(screenshot.units.count(), 0)

    @http_mock.activate
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_upload_with_image_url(self, _mocked_getaddrinfo, _mocked_get_peer) -> None:
        data = Path(TEST_SCREENSHOT).read_bytes()
        image_url = "https://example.com/test-image.png?signature=test#preview"
        http_mock.register(
            "GET",
            "https://example.com/test-image.png?signature=test",
            headers={"Content-Type": "image/png"},
            content=data,
        )

        self.make_manager()
        response = self.do_upload(image="", image_url=image_url)
        self.assertContains(response, "Obrazek")
        self.assertEqual(Screenshot.objects.count(), 1)
        image_name = Screenshot.objects.get().image.name
        assert image_name is not None
        self.assertTrue(image_name.endswith(".png"))

    @http_mock.activate
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_upload_with_image_url_invalid_extension(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        http_mock.register(
            "GET",
            "https://example.com/test-image.html",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        self.make_manager()
        response = self.do_upload(
            image="", image_url="https://example.com/test-image.html"
        )

        self.assertContains(response, "File extension")
        self.assertEqual(Screenshot.objects.count(), 0)

    @http_mock.activate
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_edit_with_image_url(self, _mocked_getaddrinfo, _mocked_get_peer) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get()
        old_name = screenshot.image.name
        old_view_url = screenshot.get_view_url()

        data = Path(TEST_SCREENSHOT).read_bytes()
        http_mock.register(
            "GET",
            "https://example.com/test-image.png",
            headers={"Content-Type": "image/png"},
            content=data,
        )

        self.client.post(
            screenshot.get_absolute_url(),
            {
                "image_url": "https://example.com/test-image.png",
                "name": "Updated screenshot",
            },
            follow=True,
        )
        screenshot.refresh_from_db()
        self.assertNotEqual(screenshot.image.name, old_name)
        self.assertNotEqual(screenshot.get_view_url(), old_view_url)

    @http_mock.activate
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_image_url_download_failure(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        """Test handling of image download failures."""
        self.make_manager()
        http_mock.register(
            "GET",
            "https://example.com/missing-image.png",
            headers={"Content-Type": "text/html"},
            status_code=301,
        )
        http_mock.register_exception(
            "GET",
            "https://example.com/broken-image.png",
            exception=httpx2.ConnectError(
                "Network error",
                request=httpx2.Request("GET", "https://example.com/broken-image.png"),
            ),
        )
        response = self.do_upload(
            image="", image_url="https://example.com/missing-image.png"
        )
        self.assertContains(
            response,
            "Unable to download image from the provided URL (HTTP status code: 301).",
        )

        response = self.do_upload(
            image="", image_url="https://example.com/broken-image.png"
        )
        self.assertContains(response, "Unable to download image from the provided URL.")

    @http_mock.activate
    def test_no_image_or_url_validation(self) -> None:
        """Test validation when neither image nor URL is provided."""
        self.make_manager()
        response = self.do_upload(image="")
        self.assertContains(
            response, "You need to provide either image file or image URL."
        )

    @http_mock.activate
    def test_both_image_and_url_provided(self) -> None:
        """Test that providing both image file and URL prioritizes the file."""
        self.make_manager()
        self.do_upload(image_url="https://example.com/should-be-ignored.png")
        self.assertEqual(Screenshot.objects.count(), 1)

    @http_mock.activate
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_invalid_image_url_content_type(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        self.make_manager()
        # Mock a non-image content type
        http_mock.register(
            "GET",
            "https://example.com/not-an-image.png",
            headers={"Content-Type": "text/html"},
        )
        response = self.do_upload(
            image="", image_url="https://example.com/not-an-image.png"
        )
        self.assertContains(response, "Unsupported image type")

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_SIZE=1)
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_invalid_image_url_size(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        self.make_manager()
        # Mock a too big image
        http_mock.register(
            "GET",
            "https://example.com/big-image.png",
            headers={"Content-Type": "image/png"},
            content=b"x" * (settings.ALLOWED_ASSET_SIZE + 1),
        )
        response = self.do_upload(
            image="", image_url="https://example.com/big-image.png"
        )
        self.assertContains(response, "Image is too big")

    @http_mock.activate
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_invalid_image_url_content(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        self.make_manager()
        # Mock a non-image content
        http_mock.register(
            "GET",
            "https://example.com/invalid-image.png",
            headers={"Content-Type": "image/png"},
            content=b"x",
        )
        response = self.do_upload(
            image="", image_url="https://example.com/invalid-image.png"
        )
        self.assertContains(response, "Upload a valid image.")

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=[".allowed.com"])
    def test_disallowed_image_url_domain(self) -> None:
        """Test validation when image URL domain is not allowed."""
        self.make_manager()
        response = self.do_upload(
            image="", image_url="https://example.com/not-allowed-image.png"
        )
        self.assertContains(response, "URL domain is not allowed.")

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=[".allowed.com"])
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_disallowed_image_url_redirect_domain(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        """Reject redirects leaving the allowed asset domains."""
        self.make_manager()
        http_mock.register(
            "GET",
            "https://images.allowed.com/redirect-image.png",
            status_code=302,
            headers={"Location": "https://proof.example.com/final-image.png"},
        )
        http_mock.register(
            "GET",
            "https://proof.example.com/final-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.do_upload(
            image="", image_url="https://images.allowed.com/redirect-image.png"
        )

        self.assertContains(response, "URL domain is not allowed.")
        self.assertEqual(Screenshot.objects.count(), 0)

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=[".allowed.com"])
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_allowed_image_url_redirect_domain(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        """Allow redirects that stay within the allowed asset domains."""
        self.make_manager()
        http_mock.register(
            "GET",
            "https://images.allowed.com/redirect-image.png",
            status_code=302,
            headers={"Location": "https://cdn.allowed.com/final-image.png"},
        )
        http_mock.register(
            "GET",
            "https://cdn.allowed.com/final-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.do_upload(
            image="", image_url="https://images.allowed.com/redirect-image.png"
        )

        screenshot = Screenshot.objects.get()
        self.assertContains(response, screenshot.name)
        self.assertEqual(screenshot.image.size, Path(TEST_SCREENSHOT).stat().st_size)

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=["*"])
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PRIVATE_GETADDRINFO,
    )
    def test_image_url_private_target(self, mocked_getaddrinfo) -> None:
        self.make_manager()
        http_mock.register(
            "GET",
            "https://private.example.com/test-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.do_upload(
            image="", image_url="https://private.example.com/test-image.png"
        )

        self.assertContains(response, "internal or non-public address")
        self.assertEqual(Screenshot.objects.count(), 0)
        mocked_getaddrinfo.assert_called_once_with(
            "private.example.com", None, 0, 1, 0, 0
        )
        self.assertEqual(len(http_mock.calls), 0)

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=["*"])
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PUBLIC_TEST_ADDRESS,
    )
    @patch("weblate.utils.outbound.socket.getaddrinfo")
    def test_image_url_private_redirect(
        self, mocked_getaddrinfo, mocked_get_peer
    ) -> None:
        def getaddrinfo(hostname, *_args, **_kwargs):
            address = (
                PRIVATE_TEST_ADDRESS
                if hostname == "private.example.com"
                else PUBLIC_TEST_ADDRESS
            )
            return [(0, 0, 0, "", (address, 443))]

        mocked_getaddrinfo.side_effect = getaddrinfo
        self.make_manager()
        http_mock.register(
            "GET",
            "https://public.example.com/redirect-image.png",
            status_code=302,
            headers={"Location": "https://private.example.com/final-image.png"},
        )
        http_mock.register(
            "GET",
            "https://private.example.com/final-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.do_upload(
            image="", image_url="https://public.example.com/redirect-image.png"
        )

        self.assertContains(response, "internal or non-public address")
        self.assertEqual(Screenshot.objects.count(), 0)
        self.assertGreaterEqual(mocked_getaddrinfo.call_count, 2)
        mocked_get_peer.assert_called_once()
        self.assertEqual(
            ["https://public.example.com/redirect-image.png"],
            [call.request.url for call in http_mock.calls],
        )

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=["*"])
    @patch(
        "weblate.utils.requests._get_response_peer_ip",
        return_value=PRIVATE_TEST_ADDRESS,
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PUBLIC_GETADDRINFO,
    )
    def test_image_url_private_peer(self, mocked_getaddrinfo, mocked_get_peer) -> None:
        self.make_manager()
        http_mock.register(
            "GET",
            "https://public.example.com/test-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.do_upload(
            image="", image_url="https://public.example.com/test-image.png"
        )

        self.assertContains(response, "internal or non-public address")
        self.assertEqual(Screenshot.objects.count(), 0)
        mocked_getaddrinfo.assert_called_once_with(
            "public.example.com", None, 0, 1, 0, 0
        )
        mocked_get_peer.assert_called_once()
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    @override_settings(
        ALLOWED_ASSET_DOMAINS=["*"], ASSET_PRIVATE_ALLOWLIST=["private.example.com"]
    )
    @patch("weblate.utils.requests._get_response_peer_ip")
    @patch("weblate.utils.outbound.socket.getaddrinfo")
    def test_image_url_allowlisted_private_target(
        self, mocked_getaddrinfo, mocked_get_peer
    ) -> None:
        self.make_manager()
        http_mock.register(
            "GET",
            "https://private.example.com/test-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.do_upload(
            image="", image_url="https://private.example.com/test-image.png"
        )

        screenshot = Screenshot.objects.get()
        self.assertContains(response, screenshot.name)
        mocked_getaddrinfo.assert_not_called()
        mocked_get_peer.assert_not_called()

    @http_mock.activate
    @override_settings(ALLOWED_ASSET_DOMAINS=["*"])
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=PRIVATE_GETADDRINFO,
    )
    def test_edit_image_url_private_target_keeps_existing_image(
        self, mocked_getaddrinfo
    ) -> None:
        self.make_manager()
        self.do_upload()
        screenshot = Screenshot.objects.get()
        old_name = screenshot.name
        old_image_name = screenshot.image.name
        http_mock.register(
            "GET",
            "https://private.example.com/test-image.png",
            headers={"Content-Type": "image/png"},
            content=Path(TEST_SCREENSHOT).read_bytes(),
        )

        response = self.client.post(
            screenshot.get_absolute_url(),
            {
                "image_url": "https://private.example.com/test-image.png",
                "name": "Updated screenshot",
            },
            follow=True,
        )

        self.assertContains(response, "internal or non-public address")
        screenshot.refresh_from_db()
        self.assertEqual(screenshot.name, old_name)
        self.assertEqual(screenshot.image.name, old_image_name)
        mocked_getaddrinfo.assert_called_once_with(
            "private.example.com", None, 0, 1, 0, 0
        )
        self.assertEqual(len(http_mock.calls), 0)


class ScreenshotVCSTest(APITestCase, RepoTestCase):
    """Test class for syncing vcs screenshots in weblate."""

    def setUp(self) -> None:
        super().setUp()
        self.user = create_test_user()
        self.user.is_superuser = True
        self.user.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.user.auth_token.key}")
        self.client.login(username="testuser", password="testpassword")

        self.component = self._create_component(
            "json",
            "intermediate/*.json",
            screenshot_filemask="*.png",
        )
        self.project = self.component.project

        # Add a screenshot linked to the component
        shot = Screenshot.objects.create(
            name="test-update",
            translation=self.component.source_translation,
            repository_filename="test-update.png",
        )
        data = Path(TEST_SCREENSHOT).read_bytes()
        half_data_size = len(data) // 2
        with tempfile.NamedTemporaryFile(suffix="png") as temp_file:
            temp_file.write(data[:half_data_size])
            temp_file.flush()
            temp_file.seek(0)
            shot.image.save("test-update", File(temp_file))

    def add_symlinked_outside_screenshot(self, filename: str) -> str:
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(rmtree, outside_dir)
        copyfile(TEST_SCREENSHOT, os.path.join(outside_dir, filename))

        link_path = os.path.join(self.component.repository.path, "linked-screenshots")
        os.symlink(outside_dir, link_path)

        def cleanup_link() -> None:
            if os.path.lexists(link_path):
                os.unlink(link_path)

        self.addCleanup(cleanup_link)
        return f"linked-screenshots/{filename}"

    def add_root_symlinked_screenshot(self, filename: str) -> str:
        link_path = os.path.join(self.component.repository.path, filename)
        os.symlink(".", link_path)

        def cleanup_link() -> None:
            if os.path.lexists(link_path):
                os.unlink(link_path)

        self.addCleanup(cleanup_link)
        return filename

    def test_update_screenshots_from_repo(self) -> None:
        # A manual link can refresh even when the mask would not discover it.
        self.component.screenshot_filemask = "screenshots/*.png"
        repository = self.component.repository
        last_revision = repository.last_revision
        screenshot = Screenshot.objects.get(
            translation__component=self.component,
            repository_filename="test-update.png",
        )
        existing_ss_size = screenshot.image.size
        existing_view_url = screenshot.get_view_url()

        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, "test-update.png"))
        with repository.lock:
            filenames = ["test-update.png"]
            repository.commit(
                "Test commit", "Foo Bar <foo@bar.com>", timezone.now(), filenames
            )
            self.component.trigger_post_update(
                previous_head=last_revision,
                skip_push=True,
                user=None,
            )

        # Verify that screenshot has been updated after the signal.
        self.assertEqual(
            Screenshot.objects.filter(
                translation__component=self.component,
                repository_filename="test-update.png",
            ).count(),
            1,
        )
        screenshot = Screenshot.objects.get(
            translation__component=self.component,
            repository_filename="test-update.png",
        )
        self.assertNotEqual(existing_ss_size, screenshot.image.size)
        self.assertNotEqual(existing_view_url, screenshot.get_view_url())

    def test_update_duplicate_repository_screenshot_paths(self) -> None:
        repository = self.component.repository
        last_revision = repository.last_revision
        original = Screenshot.objects.get(
            translation__component=self.component,
            repository_filename="test-update.png",
        )
        duplicate = Screenshot.objects.create(
            name="another screenshot",
            translation=self.component.source_translation,
            repository_filename="test-update.png",
        )
        previous_url = original.get_view_url()
        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, "test-update.png"))

        with repository.lock:
            repository.commit(
                "Test commit",
                "Foo Bar <foo@bar.com>",
                timezone.now(),
                ["test-update.png"],
            )
            self.component.trigger_post_update(
                previous_head=last_revision, skip_push=True, user=None
            )

        original.refresh_from_db()
        duplicate.refresh_from_db()
        self.assertNotEqual(original.get_view_url(), previous_url)
        self.assertTrue(duplicate.image)
        self.assertEqual(
            Screenshot.objects.filter(
                translation__component=self.component,
                repository_filename="test-update.png",
            ).count(),
            2,
        )

    def test_linked_screenshots_reuse_changed_files(self) -> None:
        repository = self.component.repository
        last_revision = repository.last_revision
        self.create_link_existing()

        with patch.object(
            repository, "get_changed_files", return_value=["test-update.png"]
        ) as get_changed_files:
            self.component.trigger_post_update(
                previous_head=last_revision,
                skip_push=True,
                user=None,
            )

        get_changed_files.assert_called_once_with(compare_to=last_revision)

    def test_update_screenshots_from_repo_rejects_symlinked_directory(self) -> None:
        repository = self.component.repository
        filename = self.add_symlinked_outside_screenshot("test-update.png")
        screenshot = Screenshot.objects.get(repository_filename="test-update.png")
        screenshot.repository_filename = filename
        screenshot.save(update_fields=["repository_filename"])
        existing_ss_size = screenshot.image.size

        with patch.object(repository, "get_changed_files", return_value=[filename]):
            self.component.trigger_post_update(
                previous_head=repository.last_revision,
                skip_push=True,
                user=None,
            )

        screenshot.refresh_from_db()
        self.assertEqual(screenshot.image.size, existing_ss_size)

    def test_update_screenshots_from_repo_rejects_root_symlink(self) -> None:
        repository = self.component.repository
        filename = self.add_root_symlinked_screenshot("root-linked.png")
        screenshot = Screenshot.objects.get(repository_filename="test-update.png")
        screenshot.repository_filename = filename
        screenshot.save(update_fields=["repository_filename"])
        existing_ss_size = screenshot.image.size

        with patch.object(repository, "get_changed_files", return_value=[filename]):
            self.component.trigger_post_update(
                previous_head=repository.last_revision,
                skip_push=True,
                user=None,
            )

        screenshot.refresh_from_db()
        self.assertEqual(screenshot.image.size, existing_ss_size)

    def test_update_screenshots_from_repo_ignores_open_error(self) -> None:
        repository = self.component.repository
        filename = "test-update.png"
        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, filename))
        screenshot = Screenshot.objects.get(repository_filename=filename)
        existing_ss_size = screenshot.image.size

        with (
            patch.object(repository, "get_changed_files", return_value=[filename]),
            patch(
                "weblate.screenshots.models.open",
                side_effect=FileNotFoundError("deleted"),
                create=True,
            ),
        ):
            self.component.trigger_post_update(
                previous_head=repository.last_revision,
                skip_push=True,
                user=None,
            )

        screenshot.refresh_from_db()
        self.assertEqual(screenshot.image.size, existing_ss_size)

    @override_settings(ALLOWED_ASSET_SIZE=1)
    def test_update_screenshots_from_repo_too_big(self) -> None:
        repository = self.component.repository
        last_revision = repository.last_revision
        existing_ss_size = Screenshot.objects.filter(
            translation__component=self.component,
            repository_filename="test-update.png",
        )[0].image.size

        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, "test-update.png"))
        with repository.lock:
            repository.commit(
                "Test commit",
                "Foo Bar <foo@bar.com>",
                timezone.now(),
                ["test-update.png"],
            )
            self.component.trigger_post_update(
                previous_head=last_revision,
                skip_push=True,
                user=None,
            )

        self.assertEqual(
            Screenshot.objects.filter(
                translation__component=self.component,
                repository_filename="test-update.png",
            )[0].image.size,
            existing_ss_size,
        )

    def test_add_screenshots_from_repo(self) -> None:
        repository = self.component.repository
        last_revision = repository.last_revision

        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, "test.png"))
        with repository.lock:
            filenames = ["test.png"]
            repository.commit(
                "Test commit", "Foo Bar <foo@bar.com>", timezone.now(), filenames
            )
            self.component.trigger_post_update(
                previous_head=last_revision,
                skip_push=True,
                user=None,
            )

        # Verify that screenshot has been added after the signal.
        self.assertEqual(
            Screenshot.objects.filter(
                translation__component=self.component,
                repository_filename="test.png",
            ).count(),
            1,
        )

    def test_add_screenshots_from_repo_rejects_symlinked_directory(self) -> None:
        repository = self.component.repository
        filename = self.add_symlinked_outside_screenshot("test.png")
        self.component.screenshot_filemask = "linked-screenshots/*.png"

        with patch.object(repository, "get_changed_files", return_value=[filename]):
            self.component.trigger_post_update(
                previous_head=repository.last_revision,
                skip_push=True,
                user=None,
            )

        self.assertFalse(
            Screenshot.objects.filter(repository_filename=filename).exists()
        )

    def test_add_screenshots_from_repo_rejects_root_symlink(self) -> None:
        repository = self.component.repository
        filename = self.add_root_symlinked_screenshot("root-linked.png")

        with patch.object(repository, "get_changed_files", return_value=[filename]):
            self.component.trigger_post_update(
                previous_head=repository.last_revision,
                skip_push=True,
                user=None,
            )

        self.assertFalse(
            Screenshot.objects.filter(repository_filename=filename).exists()
        )

    def test_add_screenshots_from_repo_ignores_open_error(self) -> None:
        repository = self.component.repository
        filename = "test-open-error.png"
        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, filename))

        with (
            patch.object(repository, "get_changed_files", return_value=[filename]),
            patch(
                "weblate.screenshots.models.open",
                side_effect=FileNotFoundError("deleted"),
                create=True,
            ),
        ):
            self.component.trigger_post_update(
                previous_head=repository.last_revision,
                skip_push=True,
                user=None,
            )

        self.assertFalse(
            Screenshot.objects.filter(repository_filename=filename).exists()
        )

    @override_settings(ALLOWED_ASSET_SIZE=1)
    def test_add_screenshots_from_repo_too_big(self) -> None:
        repository = self.component.repository
        last_revision = repository.last_revision

        copyfile(TEST_SCREENSHOT, os.path.join(repository.path, "test.png"))
        with repository.lock:
            repository.commit(
                "Test commit", "Foo Bar <foo@bar.com>", timezone.now(), ["test.png"]
            )
            self.component.trigger_post_update(
                previous_head=last_revision,
                skip_push=True,
                user=None,
            )

        self.assertEqual(
            Screenshot.objects.filter(
                translation__component=self.component,
                repository_filename="test.png",
            ).count(),
            0,
        )


class ScreenshotSelectTest(LanguageScopedScreenshotMixin, FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_manager()
        self.unit = self.get_unit()
        self.url = reverse("screenshot-select", kwargs={"unit_id": self.unit.pk})
        self.source_screenshot = Screenshot.objects.create(
            name="Source preview", translation=self.unit.source_unit.translation
        )
        self.target_screenshot = Screenshot.objects.create(
            name="Target preview", translation=self.unit.translation
        )

    def cache_text(self, screenshot: Screenshot, *lines: str, error: str = "") -> None:
        ScreenshotOCR.objects.create(
            screenshot=screenshot,
            data={"passes": [{"lines": [{"text": line} for line in lines]}]},
            error=error,
        )

    def test_ocr_matches_before_other_screenshots(self) -> None:
        self.cache_text(self.source_screenshot, "Hello")
        self.cache_text(self.target_screenshot, "HELLO,", "world!")
        pending = Screenshot.objects.create(
            name="Pending preview", translation=self.unit.translation
        )
        ScreenshotOCR.objects.create(screenshot=pending)
        failed = Screenshot.objects.create(
            name="Failed preview", translation=self.unit.translation
        )
        self.cache_text(failed, "Hello, world!", error="failed")

        response = self.client.get(self.url)
        self.assertEqual(
            list(response.context["page_obj"]),
            [self.target_screenshot, failed, pending, self.source_screenshot],
        )
        document = html.fromstring(response.content)
        self.assertEqual(
            document.xpath('//label[.//span[text()="Image text match"]]/@for'),
            [f"screenshot-choice-{self.target_screenshot.pk}"],
        )
        self.assertFalse(document.xpath('//input[@name="screenshot"][@checked]'))

        response = self.client.get(self.url, {"q": "Source"})
        self.assertEqual(list(response.context["page_obj"]), [self.source_screenshot])
        self.assertNotContains(response, "Image text match")

    def test_ocr_match_order_across_pages(self) -> None:
        self.source_screenshot.name = self.target_screenshot.name
        self.source_screenshot.save(update_fields=["name"])
        for screenshot in (self.source_screenshot, self.target_screenshot):
            self.cache_text(screenshot, "Hello, world!")

        params = {"page": 1}
        # Warm page-level caches before comparing query counts.
        self.client.get(self.url, params)
        with CaptureQueriesContext(connection) as small_list:
            self.assertEqual(self.client.get(self.url, params).status_code, 200)

        unmatched = Screenshot.objects.bulk_create(
            Screenshot(name=f"Earlier {index:02}", translation=self.unit.translation)
            for index in range(47)
        )
        with CaptureQueriesContext(connection) as full_page:
            response = self.client.get(self.url, params)
        self.assertEqual(len(full_page), len(small_list))
        self.assertEqual(
            list(response.context["page_obj"]),
            [self.source_screenshot, self.target_screenshot, *unmatched[:46]],
        )
        response = self.client.get(self.url, {"page": 2})
        self.assertEqual(list(response.context["page_obj"]), unmatched[46:])

    def test_ocr_match_requires_an_ordered_phrase_in_one_pass(self) -> None:
        Unit.objects.filter(pk=self.unit.pk).update(source="Hello world")
        self.cache_text(self.source_screenshot, "Hello draft", "Discard world")
        self.cache_text(self.target_screenshot, "world Hello")
        split = Screenshot.objects.create(
            name="Split between passes", translation=self.unit.translation
        )
        ScreenshotOCR.objects.create(
            screenshot=split,
            data={
                "passes": [
                    {"lines": [{"text": "Hello"}]},
                    {"lines": [{"text": "world"}]},
                ]
            },
        )
        matching = Screenshot.objects.create(
            name="Wrapped phrase on second pass", translation=self.unit.translation
        )
        ScreenshotOCR.objects.create(
            screenshot=matching,
            data={
                "passes": [
                    {"lines": [{"text": "world Hello"}]},
                    {"lines": [{"text": "Hello"}, {"text": "world"}]},
                ]
            },
        )

        response = self.client.get(self.url)
        self.assertEqual(
            list(response.context["page_obj"]),
            [matching, self.source_screenshot, split, self.target_screenshot],
        )
        self.assertContains(response, "Image text match", count=1)

    def test_ocr_match_with_large_cache(self) -> None:
        # Exercise a cache near the worker's line and word limits.
        lines = [
            {
                "text": " ".join(
                    f"prefix{number:05d}aaaaaaaaaa-suffix{number:05d}bbbbbbbbbb"
                    for number in range(start, start + OCR_WORDS_PER_LINE_LIMIT)
                )
            }
            for start in range(
                0,
                2 * OCR_LINE_LIMIT * OCR_WORDS_PER_LINE_LIMIT,
                OCR_WORDS_PER_LINE_LIMIT,
            )
        ]
        ScreenshotOCR.objects.create(
            screenshot=self.target_screenshot,
            data={
                "passes": [
                    {"lines": [{"text": "Hello, world!"}, *lines[1:OCR_LINE_LIMIT]]},
                    {
                        "lines": [
                            *lines[OCR_LINE_LIMIT:-1],
                            {"text": "Outside byte budget"},
                        ]
                    },
                ]
            },
        )
        response = self.client.get(self.url)
        self.assertEqual(
            list(response.context["page_obj"]),
            [self.target_screenshot, self.source_screenshot],
        )
        self.assertContains(response, "Image text match", count=1)

        Unit.objects.filter(pk=self.unit.pk).update(source="Outside byte budget")
        self.assertNotContains(self.client.get(self.url), "Image text match")

    def test_ocr_matches_text_without_word_spaces(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            source_language=Language.objects.get(code="zh_Hans")
        )
        Unit.objects.filter(pk=self.unit.pk).update(source="保存设置")
        self.cache_text(self.source_screenshot, "点击保存设置继续")
        self.cache_text(self.target_screenshot, "点击保存", "设置继续")

        response = self.client.get(self.url)
        self.assertContains(response, "Image text match", count=2)

    def test_ocr_match_keeps_symbols_and_word_boundaries(self) -> None:
        Unit.objects.filter(pk=self.unit.pk).update(source="C++")
        self.cache_text(self.source_screenshot, "C#, C++17 and XC++")
        self.cache_text(self.target_screenshot, "Learn C#")
        self.assertNotContains(self.client.get(self.url), "Image text match")
        ScreenshotOCR.objects.filter(screenshot=self.target_screenshot).update(
            data={
                "passes": [
                    {"lines": [{"text": "Learn"}, {"text": "c++ for beginners"}]}
                ]
            }
        )

        response = self.client.get(self.url)
        self.assertEqual(
            list(response.context["page_obj"]),
            [self.target_screenshot, self.source_screenshot],
        )
        self.assertContains(response, "Image text match", count=1)
        response = self.client.get(self.url, {"q": "Source"})
        self.assertNotContains(response, "Image text match")

    def test_ocr_match_without_searchable_source(self) -> None:
        self.cache_text(self.target_screenshot, "Hello world")
        Unit.objects.filter(pk=self.unit.pk).update(source="?!")
        response = self.client.get(self.url)
        self.assertEqual(
            list(response.context["page_obj"]),
            [self.source_screenshot, self.target_screenshot],
        )
        self.assertNotContains(response, "Image text match")

    def test_ocr_match_skips_oversized_source(self) -> None:
        # The first 512 characters appear in OCR but are only part of the source.
        prefix = "Hello " * 85 + "wo"
        Unit.objects.filter(pk=self.unit.pk).update(source=f"{prefix}rld")
        self.cache_text(self.target_screenshot, prefix)
        response = self.client.get(self.url)
        self.assertEqual(
            list(response.context["page_obj"]),
            [self.source_screenshot, self.target_screenshot],
        )
        self.assertNotContains(response, "Image text match")

    def test_candidates(self) -> None:
        other = self.component.translation_set.exclude(
            pk__in=[self.unit.translation_id, self.unit.source_unit.translation_id]
        ).first()
        assert other is not None
        other_screenshot = Screenshot.objects.create(
            name="Other language preview", translation=other
        )
        for screenshot in (
            other_screenshot,
            self.source_screenshot,
            self.target_screenshot,
        ):
            self.cache_text(screenshot, "Hello, world!")
        response = self.client.get(self.url)
        self.assertContains(response, "Source preview")
        self.assertContains(response, "Target preview")
        self.assertNotContains(response, "Other language preview")
        self.source_screenshot.add_unit(self.unit.source_unit, user=self.user)
        self.target_screenshot.add_unit(self.unit, user=self.user)
        response = self.client.get(self.url)
        self.assertNotContains(response, "Source preview")
        self.assertNotContains(response, "Target preview")
        self.assertContains(response, "No matching screenshots available.")

    def test_search_and_pagination(self) -> None:
        Screenshot.objects.bulk_create(
            Screenshot(name=f"Preview {index:02}", translation=self.unit.translation)
            for index in range(49)
        )
        response = self.client.get(self.url, {"q": "Preview", "page": "2"})
        self.assertEqual(response.context["page_obj"].paginator.count, 51)
        self.assertEqual(len(response.context["page_obj"]), 3)
        response = self.client.get(self.url, {"q": 'name:"Target preview"'})
        self.assertContains(response, "Target preview")
        self.assertNotContains(response, "Source preview")
        response = self.client.get(self.url, {"q": "language:cs"})
        self.assertEqual(
            list(response.context["page_obj"]),
            list(
                Screenshot.objects.filter(name__startswith="Preview").order_by(
                    "name", "pk"
                )[:48]
            ),
        )

    def test_invalid_search(self) -> None:
        response = self.client.get(self.url, {"q": "state:translated"})
        self.assertFalse(response.context["search_form"].is_valid())
        self.assertContains(response, 'class="errorlist"')

    def test_add_and_retry(self) -> None:
        for screenshot, target in (
            (self.source_screenshot, self.unit.source_unit),
            (self.target_screenshot, self.unit),
        ):
            with self.subTest(language=screenshot.translation.language_code):
                for _ in range(2):
                    response = self.client.post(self.url, {"screenshot": screenshot.pk})
                    self.assertEqual(response.json(), {"success": True})
                self.assertEqual(list(screenshot.units.all()), [target])
                change = screenshot.change_set.get(action=ActionEvents.SCREENSHOT_ADDED)
                self.assertEqual(change.unit, target)
                self.assertEqual(change.user, self.user)

    def test_source_editor(self) -> None:
        url = reverse("screenshot-select", kwargs={"unit_id": self.unit.source_unit.pk})
        response = self.client.get(url)
        self.assertContains(response, "Source preview")
        self.assertNotContains(response, "Target preview")
        response = self.client.post(url, {"screenshot": self.source_screenshot.pk})
        self.assertEqual(response.json(), {"success": True})
        self.assertEqual(
            list(self.source_screenshot.units.all()), [self.unit.source_unit]
        )

    def test_invalid_selection(self) -> None:
        other = self.component.translation_set.exclude(
            pk__in=[self.unit.translation_id, self.unit.source_unit.translation_id]
        ).first()
        assert other is not None
        screenshot = Screenshot.objects.create(name="Other language", translation=other)
        for value in ("", "invalid", -1, screenshot.pk):
            with self.subTest(value=value):
                response = self.client.post(self.url, {"screenshot": value})
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.json())
        self.assertFalse(screenshot.units.exists())
        self.assertFalse(
            Change.objects.filter(action=ActionEvents.SCREENSHOT_ADDED).exists()
        )

    def test_other_component(self) -> None:
        other = Component(
            name="Other component",
            slug="other",
            project=self.project,
            source_language=self.component.source_language,
        )
        Component.objects.bulk_create([other])
        translation = Translation(
            component=other,
            language=self.unit.translation.language,
            plural=self.unit.translation.plural,
        )
        Translation.objects.bulk_create([translation])
        screenshot = Screenshot(name="Other component preview", translation=translation)
        Screenshot.objects.bulk_create([screenshot])
        self.cache_text(screenshot, "Hello, world!")
        response = self.client.get(self.url)
        self.assertNotContains(response, "Other component preview")
        response = self.client.post(self.url, {"screenshot": screenshot.pk})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(screenshot.units.exists())

    def test_permissions(self) -> None:
        self.user.groups.remove(Group.objects.get(name="Managers"))
        self.project.remove_user(self.user)
        for method in (self.client.get, self.client.post):
            response = method(self.url, {"screenshot": self.source_screenshot.pk})
            self.assertEqual(response.status_code, 403)
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        for method in (self.client.get, self.client.post):
            response = method(self.url, {"screenshot": self.source_screenshot.pk})
            self.assertEqual(response.status_code, 404)
        self.client.logout()
        for method in (self.client.get, self.client.post):
            response = method(self.url)
            self.assertEqual(response.status_code, 302)
        self.assertFalse(self.source_screenshot.units.exists())

    def test_language_scope(self) -> None:
        self.make_language_scoped_user("cs", "screenshot.edit")
        self.cache_text(self.source_screenshot, "Hello, world!")

        response = self.client.get(self.url)
        self.assertContains(response, "Target preview")
        self.assertNotContains(response, "Source preview")

        response = self.client.post(self.url, {"screenshot": self.source_screenshot.pk})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.source_screenshot.units.exists())

        response = self.client.post(self.url, {"screenshot": self.target_screenshot.pk})
        self.assertEqual(response.json(), {"success": True})
        self.assertEqual(list(self.target_screenshot.units.all()), [self.unit])

        source_url = reverse(
            "screenshot-select", kwargs={"unit_id": self.unit.source_unit.pk}
        )
        self.assertEqual(self.client.get(source_url).status_code, 403)

        response = self.client.get(self.unit.get_absolute_url(), follow=True)
        self.assertContains(response, 'id="select-screenshot-modal"')
        response = self.client.get(
            self.unit.source_unit.get_absolute_url(), follow=True
        )
        self.assertNotContains(response, 'id="select-screenshot-modal"')

    def test_csrf_and_methods(self) -> None:
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = client.post(self.url, {"screenshot": self.source_screenshot.pk})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.put(self.url).status_code, 405)
        self.assertFalse(self.source_screenshot.units.exists())

    def test_editor_permissions(self) -> None:
        self.user.groups.clear()
        self.project.remove_user(self.user)
        group = Group.objects.create(
            name="Screenshot picker", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        role = Role.objects.create(name="Screenshot picker")
        group.roles.add(role)
        self.user.groups.add(group)
        for permission, existing, upload in (
            ("screenshot.edit", True, False),
            ("screenshot.add", False, True),
        ):
            with self.subTest(permission=permission):
                role.permissions.set([Permission.objects.get(codename=permission)])
                response = self.client.get(self.unit.get_absolute_url(), follow=True)
                self.assertEqual(response.status_code, 200)
                document = html.fromstring(response.content)
                self.assertEqual(
                    bool(document.xpath('//*[@id="select-screenshot-modal"]')), existing
                )
                self.assertEqual(
                    bool(document.xpath('//*[@id="add-screenshot-form"]')), upload
                )
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200 if existing else 403)


class ScreenshotStorageCheckTest(SimpleTestCase):
    def check_storage(self, backend: str, options: dict[str, object]) -> list[str]:
        with override_settings(
            STORAGES={
                **settings.STORAGES,
                "default": {"BACKEND": backend, "OPTIONS": options},
            }
        ):
            return [
                message.id or ""
                for message in check_screenshot_storage(
                    app_configs=None, databases=None
                )
            ]

    def test_filesystem(self) -> None:
        self.assertEqual(
            self.check_storage("django.core.files.storage.FileSystemStorage", {}), []
        )

    def test_overwrite(self) -> None:
        for backend in (
            "storages.backends.s3.S3Storage",
            "storages.backends.gcloud.GoogleCloudStorage",
        ):
            with self.subTest(backend=backend):
                # django-storages overwrites files by default
                self.assertEqual(
                    self.check_storage(backend, {"bucket_name": "weblate"}),
                    ["weblate.W053"],
                )
                self.assertEqual(
                    self.check_storage(
                        backend, {"bucket_name": "weblate", "file_overwrite": False}
                    ),
                    [],
                )
