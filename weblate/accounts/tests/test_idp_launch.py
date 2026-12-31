# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils.http import MAX_URL_REDIRECT_LENGTH
from lxml.html import fromstring
from social_core.backends.open_id_connect import OpenIdConnectAuth

from weblate.auth.models import User
from weblate.trans.tests.utils import social_core_override_settings


class IdpLaunchTest(TestCase):
    issuer = "https://id.example.com"

    def setUp(self) -> None:
        self.enterContext(
            social_core_override_settings(
                AUTHENTICATION_BACKENDS=(
                    *settings.AUTHENTICATION_BACKENDS,
                    "social_core.backends.open_id_connect.OpenIdConnectAuth",
                ),
                SOCIAL_AUTH_OIDC_KEY="client",
                SOCIAL_AUTH_OIDC_SECRET="secret",
                SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES=["idp_launch"],
            )
        )
        self.enterContext(
            patch.object(
                OpenIdConnectAuth,
                "oidc_config",
                return_value={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{self.issuer}/authorize",
                },
            )
        )
        self.launch = reverse("social:idp_launch", args=("oidc",))
        self.begin = reverse("social:begin", args=("oidc",))

    @override_settings(SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES=[])
    def test_disabled(self) -> None:
        response = self.client.get(self.launch, {"iss": self.issuer})
        self.assertEqual(response.status_code, 404)

    def test_launch(self) -> None:
        client = Client(enforce_csrf_checks=True)
        response = client.get(
            self.launch, {"iss": self.issuer, "target_link_uri": "/projects/"}
        )
        self.assertContains(response, "idp-launch.js")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        script_src = next(
            directive
            for directive in response["Content-Security-Policy"].split(";")
            if directive.strip().startswith("script-src ")
        )
        self.assertNotIn("'unsafe-inline'", script_src)
        form = fromstring(response.content).forms[0]
        self.assertEqual(form.action, self.begin)
        self.assertEqual(form.method, "POST")
        fields = dict(form.form_values())
        self.assertEqual(fields["iss"], self.issuer)
        self.assertEqual(fields["next"], "/projects/")
        self.assertEqual(fields["idp_launch"], "1")
        self.assertEqual(client.get(self.begin).status_code, 405)
        self.assertEqual(client.post(self.begin).status_code, 403)
        response = client.post(self.begin, fields)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response["Location"]).netloc, "id.example.com")
        self.assertEqual(client.session["next"], "/projects/")

    def login_after_launch(self, client: Client, target: str) -> dict[str, str]:
        params = {"iss": self.issuer, "target_link_uri": target}
        response = client.get(self.launch, params)
        fields = dict(fromstring(response.content).forms[0].form_values())

        # A password login in another tab rotates the session CSRF secret.
        user = User.objects.create_user("launch-user", password="testpassword")
        response = client.post(
            reverse("login"),
            {
                "username": user.username,
                "password": "testpassword",
                "csrfmiddlewaretoken": fields["csrfmiddlewaretoken"],
            },
        )
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        return fields

    def test_oversized_recovery_url(self) -> None:
        client = Client(enforce_csrf_checks=True)
        # Each character expands to nine bytes in the encoded query string.
        target = "/" + "界" * (MAX_URL_REDIRECT_LENGTH // 9)
        fields = self.login_after_launch(client, target)
        self.assertEqual(fields["next"], target)
        self.assertEqual(client.post(self.begin, fields).status_code, 403)

    def test_login_between_launch_and_submit(self) -> None:
        client = Client(enforce_csrf_checks=True)
        params = {"iss": self.issuer, "target_link_uri": "/projects/"}
        fields = self.login_after_launch(client, params["target_link_uri"])
        self.assertEqual(
            client.post(self.begin, fields | {"next": "/other/"}).status_code, 403
        )
        self.assertEqual(
            client.post(
                self.begin, fields, headers={"Origin": "https://other.example.com"}
            ).status_code,
            403,
        )
        response = client.post(self.begin, fields)
        self.assertRedirects(
            response,
            reverse("social:idp_launch", args=("oidc",), query=params),
            fetch_redirect_response=False,
        )
        response = client.get(response["Location"])
        self.assertRedirects(response, "/projects/", fetch_redirect_response=False)
        self.assertEqual(client.post(self.begin, fields).status_code, 403)

    def test_manual_launch(self) -> None:
        response = self.client.get(
            self.launch, {"iss": self.issuer}, headers={"Sec-Fetch-Dest": "iframe"}
        )
        self.assertNotContains(response, "idp-launch.js")
        self.assertContains(
            response, '<button type="submit">Continue</button>', html=True
        )

    def test_invalid_issuer(self) -> None:
        for backend, params in (
            ("oidc", {}),
            ("oidc", {"iss": "https://other.example.com"}),
            ("github", {"iss": self.issuer}),
        ):
            with self.subTest(backend=backend, params=params):
                url = reverse("social:idp_launch", args=(backend,))
                self.assertEqual(self.client.get(url, params).status_code, 400)

    def test_discard_unsafe_targets(self) -> None:
        for target in ("https://other.example.com/", self.launch):
            with self.subTest(target=target):
                response = self.client.get(
                    self.launch, {"iss": self.issuer, "target_link_uri": target}
                )
                self.assertEqual(response.status_code, 200)
                form = fromstring(response.content).forms[0]
                self.assertNotIn("next", dict(form.form_values()))

    def test_signed_in(self) -> None:
        self.client.force_login(User.objects.create_user("launch-user"))
        for target, expected in (
            ("/projects/", "/projects/"),
            ("https://other.example.com/", settings.LOGIN_REDIRECT_URL),
            (self.launch, settings.LOGIN_REDIRECT_URL),
        ):
            with self.subTest(target=target):
                response = self.client.get(
                    self.launch, {"iss": self.issuer, "target_link_uri": target}
                )
                self.assertRedirects(response, expected, fetch_redirect_response=False)
                response = self.client.post(
                    self.begin, {"idp_launch": "1", "iss": self.issuer, "next": target}
                )
                self.assertRedirects(response, expected, fetch_redirect_response=False)
