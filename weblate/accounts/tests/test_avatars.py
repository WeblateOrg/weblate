# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for user handling."""

from __future__ import annotations

from io import BytesIO
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx2
import pytest
from django.conf import settings
from django.core.cache import caches
from django.test import override_settings
from django.urls import reverse
from PIL import Image

from weblate.accounts import avatar
from weblate.accounts.apps import check_avatars
from weblate.auth.models import User
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.utils.tests import http_mock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

TEST_URL = (
    "https://www.gravatar.com/avatar/55502f40dc8b7c769880b10874abc9d0?d=identicon&s=32"
)


@pytest.fixture
def avatar_http_downloads(
    offline_avatar_downloads: Callable[[str, str, int], bytes],
) -> Iterator[None]:
    """Use the real downloader with HTTP mocks and an isolated avatar cache."""
    with (
        override_settings(
            CACHES={
                **settings.CACHES,
                "avatar": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "avatar-http-tests",
                },
            },
        ),
        patch.object(avatar, "download_avatar_image", new=offline_avatar_downloads),
    ):
        caches["avatar"].clear()
        yield


class AvatarTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user.email = "test@example.com"
        self.user.save()

    def test_avatar_for_email(self) -> None:
        email = cast("str", self.user.email)
        url = avatar.avatar_for_email(email, self.user.username, size=32)
        self.assertEqual(TEST_URL, url)

    @override_settings(AVATAR_URL_TEMPLATE="{AVATAR_URL_PREFIX}u/{mail_hash}/{size}")
    def test_avatar_for_email_custom_template(self) -> None:
        email = cast("str", self.user.email)
        url = avatar.avatar_for_email(email, self.user.username, size=32)
        self.assertEqual(
            "https://www.gravatar.com/u/55502f40dc8b7c769880b10874abc9d0/32", url
        )

    @override_settings(
        AVATAR_URL_TEMPLATE="{AVATAR_URL_PREFIX}avatar/{username}/{size}"
    )
    def test_avatar_for_email_custom_template_username(self) -> None:
        email = cast("str", self.user.email)
        url = avatar.avatar_for_email(email, self.user.username, size=32)
        self.assertEqual("https://www.gravatar.com/avatar/testuser/32", url)

    @override_settings(STATIC_URL="https://cdn.example.com/static/")
    def test_fallback_avatar_uses_stable_url(self) -> None:
        self.assertEqual(
            avatar.get_fallback_avatar_url(32),
            "https://cdn.example.com/static/weblate-32.png",
        )
        self.assertEqual(
            avatar.get_fallback_avatar_url(32, "api"),
            "https://cdn.example.com/static/api-32.png",
        )

    @pytest.mark.usefixtures("avatar_http_downloads")
    @http_mock.activate
    def test_avatar(self) -> None:
        image = Image.new("RGB", (32, 32))
        storage = BytesIO()
        image.save(storage, "PNG")
        imagedata = storage.getvalue()
        route = http_mock.register("GET", TEST_URL, content=imagedata)
        # Real user
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": self.user.username, "size": 32})
        )
        self.assert_png(response)
        self.assertEqual(response.content, imagedata)
        # Test caching
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": self.user.username, "size": 32})
        )
        self.assert_png(response)
        self.assertEqual(response.content, imagedata)
        self.assertEqual(len(route.calls), 1)

    @pytest.mark.usefixtures("avatar_http_downloads")
    @http_mock.activate
    def test_avatar_error(self) -> None:
        route = http_mock.register("GET", TEST_URL, status_code=503)
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": self.user.username, "size": 32})
        )
        self.assert_png(response)
        self.assertEqual(response.content, avatar.get_fallback_avatar(32))
        self.assertEqual(len(route.calls), 1)

    @override_settings(ENABLE_AVATARS=True)
    def test_avatar_check_handles_http_error(self) -> None:
        with patch(
            "weblate.accounts.apps.download_avatar_image",
            side_effect=httpx2.ConnectError("Avatar service unavailable"),
        ):
            errors = list(check_avatars(app_configs=None, databases=None))

        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].id, "weblate.E018")

    @http_mock.activate
    def test_avatar_rejects_unsupported_size_before_fetch(self) -> None:
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": self.user.username, "size": 999})
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(len(http_mock.calls), 0)

    def test_anonymous_avatar(self) -> None:
        anonymous = User.objects.get(username="anonymous")
        # Anonymous user
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": anonymous.username, "size": 32})
        )
        self.assertRedirects(
            response,
            "/static/weblate-32.png",
            fetch_redirect_response=False,
            status_code=301,
        )

    def test_avatar_noreply_weblate_local_redirect(self) -> None:
        self.user.email = "noreply-ops@weblate.org"
        self.user.save()
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": self.user.username, "size": 32})
        )
        self.assertRedirects(
            response,
            "/static/weblate-32.png",
            fetch_redirect_response=False,
            status_code=301,
        )

    def test_avatar_bots_noreply_api_redirect(self) -> None:
        self.user.email = "someuser@bots.noreply.weblate.org"
        self.user.save()
        response = self.client.get(
            reverse("user_avatar", kwargs={"user": self.user.username, "size": 32})
        )
        self.assertRedirects(
            response,
            "/static/api-32.png",
            fetch_redirect_response=False,
            status_code=301,
        )

    def test_avatar_noreply_plus_external_fetches(self) -> None:
        self.user.email = "noreply+name@gmail.com"
        self.user.save()
        with patch(
            "weblate.accounts.views.get_avatar_image",
            return_value=avatar.get_fallback_avatar(32),
        ) as get_image:
            response = self.client.get(
                reverse("user_avatar", kwargs={"user": self.user.username, "size": 32})
            )
            self.assertEqual(response.status_code, 200)
            get_image.assert_called_once()

    def test_fallback_avatar(self) -> None:
        self.assert_png_data(avatar.get_fallback_avatar(32))
