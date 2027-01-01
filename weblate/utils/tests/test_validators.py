# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import asyncio
import base64
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings

from weblate.utils.outbound import (
    _bounded_getaddrinfo,
    async_resolve_runtime_hostname,
    resolve_runtime_hostname,
    validate_runtime_ip,
    validate_runtime_url,
)
from weblate.utils.render import validate_editor, validate_repoweb
from weblate.utils.tests.network import mock_dns
from weblate.utils.validators import (
    EmailValidator,
    WeblateServiceURLValidator,
    WeblateURLValidator,
    clean_fullname,
    resolve_repo_hostname,
    resolve_repo_url,
    validate_asset_url,
    validate_backup_path,
    validate_code_site_url,
    validate_contact_url,
    validate_fediverse_url,
    validate_fedora_messaging_url,
    validate_filename,
    validate_fullname,
    validate_language_aliases,
    validate_machinery_hostname,
    validate_machinery_url,
    validate_profile_url,
    validate_project_web,
    validate_re,
    validate_repo_url,
    validate_restricted_asset_url,
    validate_username,
    validate_webhook_secret_string,
    validate_webhook_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest.mock import Mock


class LanguageAliasValidationTest(TestCase):
    def test_language_lookups_do_not_scale_queries(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            validate_language_aliases(
                ",".join(["a:en"] * 50 + [f"a:q{i:04d}" for i in range(50)])
            )
        self.assertEqual(len(queries), 1)

    def test_invalid_syntax_skips_language_query(self) -> None:
        with (
            CaptureQueriesContext(connection) as queries,
            self.assertRaises(ValidationError),
        ):
            validate_language_aliases("invalid")
        self.assertEqual(len(queries), 0)


class EditorValidatorTest(SimpleTestCase):
    def test_empty(self) -> None:
        validate_editor("")

    def test_valid(self) -> None:
        validate_editor("editor://open/?file={{ filename }}&line={{ line }}")

    def test_old_format(self) -> None:
        with self.assertRaises(ValidationError):
            validate_editor("editor://open/?file=%(file)s&line=%(line)s")

    def test_invalid_format(self) -> None:
        with self.assertRaises(ValidationError):
            validate_editor("editor://open/?file={{ fl }}&line={{ line }}")

    def test_no_scheme(self) -> None:
        with self.assertRaises(ValidationError):
            validate_editor("./local/url")

    def test_invalid_scheme(self) -> None:
        with self.assertRaises(ValidationError):
            validate_editor("javascript:alert(0)")
        with self.assertRaises(ValidationError):
            validate_editor("javaScript:alert(0)")
        with self.assertRaises(ValidationError):
            validate_editor(" javaScript:alert(0)")


class FullNameCleanTest(SimpleTestCase):
    def test_cleanup(self) -> None:
        self.assertEqual("ahoj", clean_fullname("ahoj"))
        self.assertEqual("ahojbar", clean_fullname("ahoj\x00bar"))

    def test_whitespace(self) -> None:
        self.assertEqual("ahoj", clean_fullname(" ahoj "))

    def test_none(self) -> None:
        self.assertIsNone(clean_fullname(None))

    def test_homoglyph(self) -> None:
        with self.assertRaises(ValidationError):
            validate_fullname("Alloρ")

    def test_invalid(self) -> None:
        with self.assertRaises(ValidationError):
            validate_fullname("ahoj\x00bar")

    def test_crud(self) -> None:
        with self.assertRaises(ValidationError):
            validate_fullname(".")
        with self.assertRaises(ValidationError):
            validate_fullname(", ,")
        validate_fullname("Last, First")

    def test_html(self) -> None:
        with self.assertRaises(ValidationError):
            validate_fullname("<h1>User</h1>")
        with self.assertRaises(ValidationError):
            validate_fullname("User<b>ffff</b>")


class UserNameCleanTest(SimpleTestCase):
    def test_good(self) -> None:
        validate_username("ahoj")

    def test_homoglyph(self) -> None:
        with self.assertRaises(ValidationError):
            validate_username("Alloρ")

    def test_invalid(self) -> None:
        with self.assertRaises(ValidationError):
            validate_username("ahoj\x00bar")

    def test_crud(self) -> None:
        with self.assertRaises(ValidationError):
            validate_username(".")

    def test_html(self) -> None:
        with self.assertRaises(ValidationError):
            validate_username("<h1>User</h1>")


class EmailValidatorTestCase(SimpleTestCase):
    @override_settings(
        REGISTRATION_ALLOW_DISPOSABLE_EMAILS=False, REGISTRATION_EMAIL_MATCH=".*"
    )
    def test_github_noreply(self) -> None:
        for email in (
            "octocat@users.noreply.github.com",
            "12345+octocat@users.noreply.github.com",
        ):
            with self.subTest(email=email):
                self.assertIsNone(EmailValidator()(email))

    def test_valid(self) -> None:
        validator = EmailValidator()
        self.assertIsNone(validator("noreply@example.com"))
        with self.assertRaises(ValidationError):
            validator(None)
        with self.assertRaises(ValidationError):
            validator("")
        with self.assertRaises(ValidationError):
            self.assertIsNone(validator("@example.com"))
        with self.assertRaises(ValidationError):
            self.assertIsNone(validator(".@example.com"))
        with self.assertRaises(ValidationError):
            self.assertIsNone(validator("fdfdsa@disposablemails.com"))
        with self.assertRaises(ValidationError):
            self.assertIsNone(validator("fdfdsa@disposablEMAILS.com"))

    @override_settings(REGISTRATION_ALLOW_DISPOSABLE_EMAILS=True)
    def test_disposable_allowed_by_setting(self) -> None:
        validator = EmailValidator()
        self.assertIsNone(validator("user@disposablemails.com"))


class FilenameTest(SimpleTestCase):
    def test_parent(self) -> None:
        with self.assertRaises(ValidationError):
            validate_filename("../path")

    def test_absolute(self) -> None:
        with self.assertRaises(ValidationError):
            validate_filename("/path")

    def test_good(self) -> None:
        validate_filename("path/file")

    def test_common_excluded_locations_allowed(self) -> None:
        validate_filename("dist/appstream/messages.pot")
        validate_filename("node_modules/package/messages.json")

    def test_simplification(self) -> None:
        with self.assertRaises(ValidationError):
            validate_filename("path/./file")

    def test_empty(self) -> None:
        validate_filename("")

    def test_prohibited(self) -> None:
        for path in (
            ".git/config",
            ".GIT/CONFIG",
            ".git./config",
            ".git /config",
            ".git. /config",
            ".hg/hgrc",
        ):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                validate_filename(path)
            validate_filename(path, check_prohibited=False)

    def test_prohibited_subdir(self) -> None:
        for path in (
            "path/.git/config",
            "path/.git./config",
            r"path\.Hg\hgrc",
            "path\\.Hg \\hgrc",
        ):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                validate_filename(path)
            validate_filename(path, check_prohibited=False)

    def test_foreign_vcs_metadata_allowed(self) -> None:
        for path in (
            ".svn/wc.db",
            ".bzr/README",
            "CVS/Root",
            "_darcs/patches",
            "RCS/foo,v",
            "SCCS/s.1",
            "_MTN/options",
            ".pijul/changes/one",
        ):
            with self.subTest(path=path):
                validate_filename(path)


class RegexTest(SimpleTestCase):
    def test_compile_limit(self) -> None:
        with self.assertRaisesMessage(ValidationError, "Compilation failed"):
            validate_re("a{1000000000}")

    def test_empty(self) -> None:
        with self.assertRaises(ValidationError):
            validate_re("(Min|Short|)$", allow_empty=False)
        validate_re("(Min|Short)$", allow_empty=False)

    def test_syntax(self) -> None:
        with self.assertRaises(ValidationError):
            validate_re("(Min|Short")
        validate_re("(Min|Short)")

    def test_groups(self) -> None:
        with self.assertRaises(ValidationError):
            validate_re("(Min|Short)", ("component",))
        validate_re("(?P<component>Min|Short)", ("component",))

    def test_timeout(self) -> None:
        with patch("weblate.utils.validators.compile_regex") as mock_compile:
            mock_compile.return_value.match.side_effect = TimeoutError("timed out")

            with self.assertRaisesMessage(
                ValidationError,
                "The regular expression is too complex and took too long to evaluate.",
            ):
                validate_re("(Min|Short)")


class WebhookSecretTestCase(SimpleTestCase):
    def test_empty(self) -> None:
        validate_webhook_secret_string("")

    def test_basic(self) -> None:
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string("whsec_")
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string("whsec_21132123")

    def test_base64(self) -> None:
        value = base64.b64encode(b"x" * 30).decode("utf-8")
        validate_webhook_secret_string(f"whsec_{value}")
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string(f"whsec_{value[:-1]}")

    def test_length(self) -> None:
        value = base64.b64encode(b"x" * 30).decode("utf-8")
        validate_webhook_secret_string(f"whsec_{value}")
        validate_webhook_secret_string(value)

        value = base64.b64encode(b"x" * 20).decode("utf-8")
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string(f"whsec_{value}")
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string(value)

        value = base64.b64encode(b"x" * 70).decode("utf-8")
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string(f"whsec_{value}")
        with self.assertRaises(ValidationError):
            validate_webhook_secret_string(value)


class WebhookURLTest(SimpleTestCase):
    def test_private(self) -> None:
        with (
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            validate_webhook_url("https://private.example/hook")
        self.assertIn("internal or non-public address", str(error.exception))

    def test_mixed_public_and_private_resolution_rejected(self) -> None:
        with (
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[
                    (0, 0, 0, "", ("93.184.216.34", 443)),
                    (0, 0, 0, "", ("127.0.0.1", 443)),
                ],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            resolve_repo_url("https://mixed.example/repo.git")

        self.assertIn("internal or non-public address", str(error.exception))

    def test_private_disabled(self) -> None:
        with (
            override_settings(WEBHOOK_RESTRICT_PRIVATE=False),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_webhook_url("https://private.example/hook")

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_unresolved_rejected(self, mocked_getaddrinfo: Mock) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_webhook_url("https://unresolved.example/hook")

        self.assertIn("Could not resolve the URL domain", str(error.exception))
        mocked_getaddrinfo.assert_called_once_with("unresolved.example", None, type=1)

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_unresolved_allowlisted(self, mocked_getaddrinfo: Mock) -> None:
        with override_settings(WEBHOOK_PRIVATE_ALLOWLIST=["unresolved.example"]):
            validate_webhook_url("https://unresolved.example/hook")

        mocked_getaddrinfo.assert_not_called()

    def test_private_allowlisted(self) -> None:
        with (
            override_settings(WEBHOOK_PRIVATE_ALLOWLIST=["private.example"]),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_webhook_url("https://private.example/hook")


class FedoraMessagingURLTest(SimpleTestCase):
    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_valid(self) -> None:
        validate_fedora_messaging_url("amqp://broker.example/%2F")
        validate_fedora_messaging_url(
            "amqps://user:password@broker.example:5671/vhost"  # kingfisher:ignore
        )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=True, WEBHOOK_PRIVATE_ALLOWLIST=[])
    def test_resolution_can_be_deferred(self) -> None:
        with patch("weblate.utils.outbound.socket.getaddrinfo") as resolve:
            validate_fedora_messaging_url("amqp://broker.example/vhost", resolve=False)
            resolve.assert_not_called()

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=True, WEBHOOK_PRIVATE_ALLOWLIST=[])
    def test_deferred_resolution_preserves_url_checks(self) -> None:
        with patch("weblate.utils.outbound.socket.getaddrinfo") as resolve:
            for url in (
                "https://broker.example",
                "amqp://127.0.0.1",
                "amqp://broker.example?heartbeat=10",
                "amqp://broker.example#fragment",
            ):
                with self.subTest(url=url), self.assertRaises(ValidationError):
                    validate_fedora_messaging_url(url, resolve=False)
            resolve.assert_not_called()

    def test_invalid_scheme(self) -> None:
        with self.assertRaises(ValidationError):
            validate_fedora_messaging_url("https://broker.example")

    def test_private(self) -> None:
        with (
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 5672))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            validate_fedora_messaging_url("amqp://private.example/%2F")
        self.assertIn("internal or non-public address", str(error.exception))

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_private_disabled(self) -> None:
        with patch(
            "weblate.utils.outbound.socket.getaddrinfo",
            return_value=[(0, 0, 0, "", ("127.0.0.1", 5672))],
        ):
            validate_fedora_messaging_url("amqp://private.example/%2F")

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_unresolved_rejected(self, mocked_getaddrinfo: Mock) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_fedora_messaging_url("amqp://unresolved.example/%2F")

        self.assertIn("Could not resolve the URL domain", str(error.exception))
        mocked_getaddrinfo.assert_called_once_with("unresolved.example", None, type=1)

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_unresolved_allowlisted(self, mocked_getaddrinfo: Mock) -> None:
        with override_settings(WEBHOOK_PRIVATE_ALLOWLIST=["unresolved.example"]):
            validate_fedora_messaging_url("amqp://unresolved.example/%2F")

        mocked_getaddrinfo.assert_not_called()

    def test_private_allowlisted(self) -> None:
        with (
            override_settings(WEBHOOK_PRIVATE_ALLOWLIST=["private.example"]),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 5672))],
            ),
        ):
            validate_fedora_messaging_url("amqp://private.example/%2F")


class WebsiteTest(SimpleTestCase):
    @mock_dns("weblate.org")
    def test_regexp(self) -> None:
        validate_project_web("https://weblate.org")
        with (
            override_settings(PROJECT_WEB_RESTRICT_RE="https://weblate.org"),
            self.assertRaises(ValidationError) as error,
        ):
            validate_project_web("https://weblate.org")
        with override_settings(
            PROJECT_WEB_RESTRICT_RE="https://weblate.org",
            PROJECT_WEB_RESTRICT_ALLOWLIST={"trusted-project"},
        ):
            validate_project_web("https://weblate.org", project_slug="trusted-project")
        with override_settings(
            PROJECT_WEB_RESTRICT_RE="https://weblate.org",
            PROJECT_WEB_RESTRICT_ALLOWLIST={"Trusted-Project"},
        ):
            validate_project_web("https://weblate.org", project_slug="trusted-project")

        self.assertIn("matches a restricted pattern", str(error.exception))

    def test_host(self) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_project_web("https://localhost")
        self.assertIn("uses a restricted host", str(error.exception))
        with self.assertRaises(ValidationError):
            validate_project_web("https://localHOST")
        with override_settings(
            PROJECT_WEB_RESTRICT_HOST={}, PROJECT_WEB_RESTRICT_PRIVATE=False
        ):
            validate_project_web("https://localhost")
        with override_settings(PROJECT_WEB_RESTRICT_HOST={"example.com"}):
            with self.assertRaises(ValidationError) as error:
                validate_project_web("https://example.com")
            self.assertIn("uses a restricted host", str(error.exception))
            with self.assertRaises(ValidationError):
                validate_project_web("https://foo.example.com")
        with override_settings(
            PROJECT_WEB_RESTRICT_HOST={"example.com"},
            PROJECT_WEB_RESTRICT_ALLOWLIST={"trusted-project"},
        ):
            validate_project_web(
                "https://foo.example.com", project_slug="trusted-project"
            )

    def test_numeric(self) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_project_web("https://1.1.1.1")
        self.assertIn("uses a numeric IP address", str(error.exception))
        with self.assertRaises(ValidationError):
            validate_project_web("https://[2606:4700:4700::1111]")
        with override_settings(
            PROJECT_WEB_RESTRICT_NUMERIC=False, PROJECT_WEB_RESTRICT_PRIVATE=False
        ):
            validate_project_web("https://[2606:4700:4700::1111]")
            validate_project_web("https://1.1.1.1")
        with override_settings(PROJECT_WEB_RESTRICT_ALLOWLIST={"trusted-project"}):
            validate_project_web("https://1.1.1.1", project_slug="trusted-project")

    def test_private(self) -> None:
        with (
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            validate_project_web("https://private.example")
        self.assertIn("internal or non-public address", str(error.exception))
        with (
            self.assertRaises(ValidationError),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("::1", 443))],
            ),
        ):
            validate_project_web("https://private-v6.example")
        with (
            override_settings(PROJECT_WEB_RESTRICT_PRIVATE=False),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_project_web("https://private.example")
        with (
            override_settings(PROJECT_WEB_RESTRICT_ALLOWLIST={"trusted-project"}),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_project_web(
                "https://private.example", project_slug="trusted-project"
            )

    def test_repoweb_private(self) -> None:
        with (
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(ValidationError),
        ):
            validate_repoweb("https://private.example/{{ filename }}")
        with (
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("::1", 443))],
            ),
            self.assertRaises(ValidationError),
        ):
            validate_repoweb("https://private-v6.example/{{ filename }}")
        with (
            override_settings(PROJECT_WEB_RESTRICT_PRIVATE=False),
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_repoweb("https://private.example/{{ filename }}")

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=UnicodeError("label empty or too long"),
    )
    def test_project_web_malformed_idna_is_validation_error(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_project_web("https://a..b")

        self.assertIn("Could not resolve the URL domain", str(error.exception))
        mocked_getaddrinfo.assert_not_called()

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=UnicodeError("label empty or too long"),
    )
    def test_repoweb_malformed_idna_is_validation_error(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_repoweb("https://a..b/{{ filename }}")

        self.assertIn("Could not resolve the URL domain", str(error.exception))
        mocked_getaddrinfo.assert_not_called()

    def verify_validator(self, validator: Callable[[str], None]) -> None:
        validator("https://1.1.1.1")
        validator("http://1.1.1.1")
        validator("https://[2606:4700:4700::1111]")
        validator("https://domain.tld:5000")
        validator("https://user:password@domain.tld/path")  # kingfisher:ignore
        validator("https://user%5C@domain.tld/path")
        with self.assertRaises(ValidationError):
            validator("ftp://domain.tld")
        with self.assertRaises(ValidationError):
            # The first "e" is replaced with a Cyrillic character
            validator("https://wеblate.org")
        with self.assertRaisesMessage(ValidationError, "Enter a valid URL."):
            validator(r"https://127.0.0.1:8080\@domain.tld/path")
        with self.assertRaisesMessage(ValidationError, "Enter a valid URL."):
            validator(r"https://domain.tld/path\file")

    def test_url_validator(self) -> None:
        validator = WeblateURLValidator()
        self.verify_validator(validator)

    def test_service_url_validator(self) -> None:
        validator = WeblateServiceURLValidator()
        self.verify_validator(validator)
        validator("https://domain:5000")

    @override_settings(ALLOWED_ASSET_DOMAINS=[".allowed.com"])
    def test_asset_url_validator(self) -> None:
        validate_asset_url("https://cdn.allowed.com/image.png")
        with self.assertRaises(ValidationError):
            validate_asset_url("https://blocked.example.com/image.png")

    @override_settings(ALLOWED_ASSET_DOMAINS=["*"])
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    def test_restricted_asset_url_validator_rejects_private(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_restricted_asset_url("https://private.example/messages.html")

        self.assertIn("internal or non-public address", str(error.exception))
        mocked_getaddrinfo.assert_called_once_with("private.example", None, type=1)

    @override_settings(
        ALLOWED_ASSET_DOMAINS=["*"], ASSET_PRIVATE_ALLOWLIST=["private.example"]
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    def test_restricted_asset_url_validator_allows_private_allowlist(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        validate_restricted_asset_url("https://private.example/messages.html")

        mocked_getaddrinfo.assert_not_called()

    def test_machinery_url_validator(self) -> None:
        validate_machinery_url("http://127.0.0.1:11434", allow_private_targets=True)
        validate_machinery_url("https://api.deepl.com/", allow_private_targets=False)
        with self.assertRaises(ValidationError):
            validate_machinery_url(
                "http://127.0.0.1:11434", allow_private_targets=False
            )

    def test_machinery_url_validator_rejects_shared_address_space(self) -> None:
        with self.assertRaises(ValidationError):
            validate_machinery_url(
                "http://100.64.0.1:11434", allow_private_targets=False
            )

    @override_settings(ALLOWED_MACHINERY_DOMAINS=["ollama"])
    def test_machinery_hostname_allowlist(self) -> None:
        validate_machinery_hostname("ollama", allow_private_targets=False)

    def test_machinery_hostname_rejects_loopback_with_port(self) -> None:
        with self.assertRaises(ValidationError):
            validate_machinery_hostname("127.0.0.1:11434", allow_private_targets=False)


class BackupTest(SimpleTestCase):
    def test_ssh(self) -> None:
        with self.assertRaises(ValidationError):
            validate_backup_path("ssh://")
        validate_backup_path("ssh://example.com/path")
        validate_backup_path("user@host:/path/to/repo")
        validate_backup_path(
            "ssh://u123456-sub0@u113456-sub0.your-storagebox.de:23/./backups "
        )

    def test_filesystem(self) -> None:
        validate_backup_path("/backups")
        with self.assertRaises(ValidationError):
            validate_backup_path("./backups")
        validate_backup_path(os.path.join(settings.DATA_DIR, "..", "backups"))
        with self.assertRaises(ValidationError):
            validate_backup_path(os.path.join(settings.DATA_DIR, "backups"))
        validate_backup_path(os.path.join(settings.DATA_DIR, "remote-backups"))


class ProfileURLTest(SimpleTestCase):
    def test_accepts_profile_pages(self) -> None:
        for url in (
            "https://example.org/",
            "https://codeberg.org/user",
            "https://mastodon.example/@user",
        ):
            validate_profile_url(url)

    def test_rejects_direct_download_paths(self) -> None:
        for url in (
            "https://example.org/file.zip",
            "https://example.org/file.ZIP",
            "https://github.com/Tedixx/i/raw/i/i.zip",
            "https://example.org/file%2Ezip",
            "https://example.org/archive.tar.gz",
        ):
            with self.assertRaises(ValidationError):
                validate_profile_url(url)

    def test_ignores_query_string_filenames(self) -> None:
        validate_profile_url("https://example.org/profile?file=tool.zip")

    def test_rejects_userinfo(self) -> None:
        for url in (
            "https://user@example.org/profile",
            "https://user:password@example.org/profile",
        ):
            with self.assertRaises(ValidationError):
                validate_profile_url(url)

    def test_rejects_private_targets(self) -> None:
        for url in (
            "https://127.0.0.1/profile",
            "https://[::1]/profile",
            "https://192.168.1.1/profile",
            "https://localhost/profile",
            "https://intranet/profile",
        ):
            with self.assertRaises(ValidationError):
                validate_profile_url(url)


class CodeSiteURLTest(SimpleTestCase):
    def test_accepts_code_profile_pages(self) -> None:
        for url in (
            "https://codeberg.org/user",
            "https://codeberg.org/user/project",
            "https://gitlab.example/group/subgroup/project",
            "https://gitlab.com/user.name",
            "https://sr.ht/~user",
            "https://sr.ht/~user/project",
            "https://gitlab.example/-/u/12345",
        ):
            validate_code_site_url(url)

    def test_rejects_non_profile_paths(self) -> None:
        for url in (
            "https://codeberg.org/explore/repos",
            "https://codeberg.org/explore",
            "https://codeberg.org/user/three.js",
            "https://gitlab.example/group/subgroup/tool.zip",
            "https://gitlab.example/group/subgroup/project/-/archive/main/tool.zip",
            "https://github.example/user/repo/archive/refs/tags/v1.0.zip",
            "https://gitlab.example/-/profile/account",
            "https://example.org/",
            "https://codeberg.org/user#projects",
        ):
            with self.assertRaises(ValidationError):
                validate_code_site_url(url)


class ContactURLTest(SimpleTestCase):
    def test_accepts_contact_pages(self) -> None:
        for url in (
            "https://signal.me/#eu/example",
            "https://t.me/example",
            "https://matrix.to/#/@user:example.org",
            "https://example.org/users/contact",
        ):
            validate_contact_url(url)

    def test_rejects_direct_download_paths(self) -> None:
        for url in (
            "https://example.org/file.zip",
            "https://example.org/file.ZIP",
            "https://github.com/Tedixx/i/raw/i/i.zip",
            "https://example.org/file%2Ezip",
            "https://example.org/archive.tar.gz",
        ):
            with self.assertRaises(ValidationError):
                validate_contact_url(url)

    def test_ignores_query_string_filenames(self) -> None:
        validate_contact_url("https://example.org/contact?file=tool.zip")

    def test_rejects_userinfo(self) -> None:
        for url in (
            "https://user@example.org/contact",
            "https://user:password@example.org/contact",
        ):
            with self.assertRaises(ValidationError):
                validate_contact_url(url)

    def test_rejects_private_targets(self) -> None:
        for url in (
            "https://127.0.0.1/contact",
            "https://[::1]/contact",
            "https://192.168.1.1/contact",
            "https://localhost/contact",
            "https://intranet/contact",
        ):
            with self.assertRaises(ValidationError):
                validate_contact_url(url)


class FediverseURLTest(SimpleTestCase):
    def test_accepts_fediverse_profile_pages(self) -> None:
        for url in (
            "https://social.example/example",
            "https://mastodon.example/@example",
            "https://mastodon.example/users/example",
            "https://peertube.example/accounts/example",
            "https://friendica.example/profile/example",
            "https://hubzilla.example/channel/example",
            "https://lemmy.example/u/example",
            "https://social.example/web/@example",
            "https://social.example/@example@example.org",
            "https://diaspora.example/people/0123456789abcdef",
        ):
            validate_fediverse_url(url)

    def test_rejects_non_profile_paths(self) -> None:
        for url in (
            "https://mastodon.example/@example/with_replies",
            "https://mastodon.example/tags/weblate",
            "https://mastodon.example/@example/123",
            "https://bsky.example/profile/example.bsky.social",
            "https://example.org/",
            "https://mastodon.example/@example?foo=bar",
        ):
            with self.assertRaises(ValidationError):
                validate_fediverse_url(url)


class OutboundAddressValidationTest(SimpleTestCase):
    @override_settings(
        VCS_ALLOW_HOSTS=[], VCS_PRIVATE_ALLOWLIST=[], VCS_RESTRICT_PRIVATE=True
    )
    def test_repository_resolution_uses_validation_deadline(self) -> None:
        with (
            patch(
                "weblate.vcs.validation.remaining_validation_timeout",
                return_value=0.25,
            ),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 0))],
            ) as resolver,
        ):
            self.assertEqual(resolve_repo_hostname("example.org"), ("93.184.216.34",))
            resolver.assert_called_once_with("example.org", 0.25)

    def test_bounded_resolution_validates_returned_address(self) -> None:
        with patch(
            "weblate.utils.outbound._bounded_getaddrinfo",
            return_value=[(0, 0, 0, "", ("93.184.216.34", 0))],
        ) as resolver:
            self.assertEqual(
                resolve_runtime_hostname(
                    "example.org", allow_private_targets=False, timeout=0.5
                ),
                ("93.184.216.34",),
            )
            resolver.assert_called_once_with("example.org", 0.5)

        with (
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 0))],
            ),
            self.assertRaises(ValidationError),
        ):
            resolve_runtime_hostname(
                "example.org", allow_private_targets=False, timeout=0.5
            )

    @patch("weblate.utils.outbound.subprocess.run")
    def test_bounded_resolution_times_out(self, run: Mock) -> None:
        run.side_effect = subprocess.TimeoutExpired("resolver", 0.1)
        with self.assertRaises(subprocess.TimeoutExpired):
            _bounded_getaddrinfo("example.org", 0.1)
        self.assertEqual(run.call_args.kwargs["timeout"], 0.1)

    @patch("weblate.utils.outbound.get_running_loop")
    def test_async_resolve_runtime_hostname(self, mocked_get_loop: Mock) -> None:
        resolver = AsyncMock(
            return_value=[
                (0, 0, 0, "", ("93.184.216.34", 443)),
                (0, 0, 0, "", ("2001:4860:4860::8888", 443)),
            ]
        )
        mocked_get_loop.return_value = MagicMock(getaddrinfo=resolver)

        addresses = asyncio.run(
            async_resolve_runtime_hostname("faß.de", allow_private_targets=False)
        )

        self.assertEqual(
            addresses,
            ("93.184.216.34", "2001:4860:4860::8888"),
        )
        resolver.assert_awaited_once_with("xn--fa-hia.de", None, type=1)

    def test_validate_runtime_ip_rejects_shared_address_space(self) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_runtime_ip("100.64.0.1", allow_private_targets=False)
        self.assertIn("internal or non-public address", str(error.exception))

    def test_validate_runtime_ip_rejects_special_use_ranges(self) -> None:
        for label, address in (
            ("6to4 relay anycast", "192.88.99.1"),
            ("IPv4 multicast", "224.0.0.1"),
            ("IPv4 multicast documentation", "233.252.0.1"),
            ("IPv6 Segment Routing", "5f00::1"),
            ("ORCHIDv2", "2001:20::1"),
            ("IPv6 multicast", "ff00::1"),
        ):
            with self.subTest(case=label, address=address):
                with self.assertRaises(ValidationError) as error:
                    validate_runtime_ip(address, allow_private_targets=False)
                self.assertIn("internal or non-public address", str(error.exception))

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("100.64.0.1", 443))],
    )
    def test_validate_runtime_url_rejects_shared_address_space(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_runtime_url(
                "https://shared-address-space.example",
                allow_private_targets=False,
            )
        self.assertIn("internal or non-public address", str(error.exception))

        mocked_getaddrinfo.assert_called_once_with(
            "shared-address-space.example", None, type=1
        )

    def test_validate_runtime_ip_rejects_ipv6_transition_wrappers(self) -> None:
        """
        6to4, NAT64 and IPv4-compatible wrappers must be rejected.

        On hosts where the kernel has NAT64 translation configured, traffic to
        the NAT64 well-known prefix is forwarded to the embedded IPv4 endpoint.
        """
        for label, wrapped_address in (
            ("6to4 IMDS", "2002:a9fe:a9fe::"),
            ("6to4 ECS", "2002:a9fe:aa02::"),
            ("6to4 loopback", "2002:7f00:1::"),
            ("6to4 RFC1918", "2002:a00:1::"),
            ("6to4 public IPv4", "2002:808:808::"),
            ("NAT64 IMDS", "64:ff9b::a9fe:a9fe"),
            ("NAT64 loopback", "64:ff9b::7f00:1"),
            ("NAT64 RFC1918", "64:ff9b::a00:1"),
            ("NAT64 multicast", "64:ff9b::e000:1"),
            ("NAT64 6to4 relay anycast", "64:ff9b::c058:6301"),
            ("IPv4-compat", "::a00:1"),
            ("IPv4-compat multicast", "::e000:1"),
            ("IPv4-compat 6to4 relay anycast", "::c058:6301"),
        ):
            with self.subTest(case=label, address=wrapped_address):
                with self.assertRaises(ValidationError) as error:
                    validate_runtime_ip(wrapped_address, allow_private_targets=False)
                self.assertIn("internal or non-public address", str(error.exception))

    def test_validate_runtime_ip_rejects_nat64_local_use_suffix(self) -> None:
        with self.assertRaises(ValidationError) as error:
            validate_runtime_ip("64:ff9b:1::808:808", allow_private_targets=False)
        self.assertIn("internal or non-public address", str(error.exception))

    def test_validate_runtime_ip_permits_public_ipv6(self) -> None:
        """
        Legitimate public IPv6 must still be accepted.

        The unwrap helper must not over-block.
        """
        for address in (
            "2606:4700:4700::1111",  # Cloudflare 1.1.1.1
            "2001:4860:4860::8888",  # Google 8.8.8.8
        ):
            with self.subTest(address=address):
                validate_runtime_ip(address, allow_private_targets=False)

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("2002:a9fe:a9fe::", 0, 0, 0))],
    )
    def test_validate_runtime_url_rejects_6to4_imds(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        """
        Hostnames resolving to 6to4 metadata wrappers must be rejected.

        When a hostname's AAAA record resolves to a 6to4 wrapper of the
        AWS / GCP / Azure / Oracle metadata IPv4, validate_runtime_url must
        reject it.
        """
        with self.assertRaises(ValidationError) as error:
            validate_runtime_url(
                "https://attacker.example", allow_private_targets=False
            )
        self.assertIn("internal or non-public address", str(error.exception))


class RepoURLValidationTestCase(SimpleTestCase):
    def test_unsafe_characters(self) -> None:
        for character in ("\r", "\n", "\x00"):
            with (
                self.subTest(character=repr(character)),
                patch("weblate.vcs.ssh.resolve_ssh_destination") as resolve_destination,
                patch("weblate.utils.outbound._bounded_getaddrinfo") as getaddrinfo,
                self.assertRaisesMessage(
                    ValidationError, "Repository URL contains unsafe characters."
                ),
            ):
                validate_repo_url(
                    f"ssh://username@example.com/repository{character}injected"
                )
            resolve_destination.assert_not_called()
            getaddrinfo.assert_not_called()

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        return_value=[
            (0, 0, 0, "", ("93.184.216.34", 443)),
            (0, 0, 0, "", ("2001:4860:4860::8888", 443, 0, 0)),
            (0, 0, 0, "", ("93.184.216.34", 443)),
        ],
    )
    def test_resolve_repo_url_retains_validated_addresses(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        target = resolve_repo_url("https://example.com/repo.git")

        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target.hostname, "example.com")
        self.assertEqual(target.port, 443)
        self.assertEqual(target.addresses, ("93.184.216.34", "2001:4860:4860::8888"))
        self.assertTrue(target.requires_pinning)

    @override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"})
    def test_repo_url_rejects_host_changed_by_python_lowercase(self) -> None:
        with patch("weblate.utils.outbound._bounded_getaddrinfo") as getaddrinfo:
            for url in (
                "https://ΟΣ-x.example/repo.git",
                "https://user:pass@ΟΣ-x.example:8443/repo.git",
                "git@ΟΣ-x.example:repo.git",
            ):
                with self.subTest(url=url), self.assertRaises(ValidationError) as error:
                    resolve_repo_url(url)
                self.assertEqual(error.exception.code, "url_parse_invalid")
            getaddrinfo.assert_not_called()

    @override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}, VCS_RESTRICT_PRIVATE=False)
    def test_repo_url_accepts_ascii_case_with_underscore(self) -> None:
        target = resolve_repo_url("git@Build_Server:repo.git")

        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target.hostname, "build_server")

    def test_file_rejected(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            self.assertRaises(ValidationError),
        ):
            validate_repo_url("file:///home/weblate")

    def test_invalid(self) -> None:
        with self.assertRaises(ValidationError):
            validate_repo_url("[/weblate")

    def test_invalid_port(self) -> None:
        for url in (
            "https://example.com:65536/repo.git",
            "https://example.com:bad/repo",
        ):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                validate_repo_url(url)

    def test_file(self) -> None:
        with override_settings(VCS_ALLOW_SCHEMES={"https", "ssh", "file"}):
            validate_repo_url("file:///home/weblate")

    def test_file_localhost(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh", "file"}),
            self.assertRaisesMessage(ValidationError, "Could not parse URL."),
        ):
            validate_repo_url("file://localhost/home/weblate")

    def test_file_nonlocal_host(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh", "file"}),
            self.assertRaisesMessage(ValidationError, "Could not parse URL."),
        ):
            validate_repo_url("file://example.com/home/weblate")

    def test_file_not_filtered_by_allow_hosts(self) -> None:
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh", "file"},
            VCS_ALLOW_HOSTS={"example.com"},
        ):
            validate_repo_url("file:///home/weblate")

    def test_local_path_rejected_without_file_scheme(self) -> None:
        with (
            override_settings(
                VCS_ALLOW_SCHEMES={"https", "ssh"},
                VCS_ALLOW_HOSTS={"example.com"},
            ),
            self.assertRaisesMessage(
                ValidationError, "Fetching VCS repository using file is not allowed."
            ),
        ):
            validate_repo_url("/home/weblate")

    def test_local_path_not_filtered_by_allow_hosts(self) -> None:
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh", "file"},
            VCS_ALLOW_HOSTS={"example.com"},
        ):
            validate_repo_url("/home/weblate")

    def test_weblate(self) -> None:
        with override_settings(VCS_ALLOW_SCHEMES={"https", "ssh", "file"}):
            validate_repo_url("weblate://home/weblate")

    def test_local(self) -> None:
        with override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}):
            validate_repo_url("local:")

    def test_internal_scheme_rejected(self) -> None:
        for scheme, url in (
            ("local", "local:/../../home/weblate"),
            ("local", "local://home/weblate"),
            ("local", "local:home/weblate"),
            ("local", "LOCAL:"),
            ("weblate", "weblate:/../../home/weblate"),
            ("weblate", "weblate:home/weblate"),
            ("weblate", "WEBLATE://home/weblate"),
        ):
            with (
                self.subTest(url=url),
                override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
                self.assertRaisesMessage(
                    ValidationError,
                    f"Fetching VCS repository using {scheme} is not allowed.",
                ),
            ):
                validate_repo_url(url)

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    def test_https(self, mocked_getaddrinfo: Mock) -> None:
        with override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}):
            validate_repo_url("https://example.com/weblate.git")
            validate_repo_url("https://user@example.com/weblate.git")
            validate_repo_url("https://user:pass@example.com/weblate.git")
        self.assertEqual(mocked_getaddrinfo.call_count, 3)

    def test_https_allow(self) -> None:
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh"}, VCS_ALLOW_HOSTS={"example.com"}
        ):
            validate_repo_url("https://example.com/weblate.git")
            validate_repo_url("https://user@example.com/weblate.git")
            validate_repo_url("https://user:pass@example.com/weblate.git")
            with self.assertRaises(ValidationError):
                validate_repo_url("https://github.com/weblate.git")
            with self.assertRaises(ValidationError):
                validate_repo_url("https://user@gitlab.com/weblate.git")

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        return_value=[(0, 0, 0, "", ("93.184.216.34", 22))],
    )
    def test_ssh(self, mocked_getaddrinfo: Mock) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            patch(
                "weblate.vcs.ssh.resolve_ssh_destination",
                side_effect=lambda hostname, _username, port: (
                    hostname,
                    port or 22,
                ),
            ) as resolve_destination,
        ):
            validate_repo_url("ssh://username@example.com/path")
            validate_repo_url("username@example.com:path")
            validate_repo_url("username@example.com:path/to/repository")
        self.assertEqual(mocked_getaddrinfo.call_count, 3)
        self.assertEqual(resolve_destination.call_count, 3)

    def test_ambiguous_relative_path_rejected(self) -> None:
        with override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}):
            for url in (
                "example.com/repo",
                "example.com/repo:name",
                "username@example.com/path",
                "username@example.com/repo:name",
                "repository",
            ):
                with (
                    self.subTest(url=url),
                    self.assertRaisesMessage(
                        ValidationError,
                        "Fetching VCS repository using file is not allowed.",
                    ),
                ):
                    validate_repo_url(url)

    def test_scp_style_can_be_rejected_by_backend(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            self.assertRaisesMessage(ValidationError, "Could not parse URL."),
        ):
            resolve_repo_url(
                "git@github.com:repository",
                allow_scp_style=False,
            )

    def test_ssh_effective_destination(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            patch(
                "weblate.vcs.ssh.resolve_ssh_destination",
                return_value=("effective.example", 2222),
            ) as resolve_destination,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 2222))],
            ) as getaddrinfo,
        ):
            validate_repo_url("git@alias.example:repo.git")

        resolve_destination.assert_called_once_with("alias.example", "git", None)
        self.assertEqual(getaddrinfo.call_args.args[0], "effective.example")

    def test_ext_rejected(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            self.assertRaises(ValidationError),
        ):
            validate_repo_url('ext::sh -c "id" dummy')

    def test_ssh_without_host(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            self.assertRaisesMessage(ValidationError, "Could not parse URL."),
        ):
            validate_repo_url("ssh:///path")

    def test_ssh_allow(self) -> None:
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh"}, VCS_ALLOW_HOSTS={"example.com"}
        ):
            validate_repo_url("ssh://username@example.com/path")
            validate_repo_url("username@example.com:path")
            validate_repo_url("username@example.com:path/to/repository")
            with self.assertRaises(ValidationError):
                validate_repo_url("git@github.com:weblate.git")
            with self.assertRaises(ValidationError):
                validate_repo_url("user@gitlab.com/weblate.git")

    def test_ssh_allow_git_host(self) -> None:
        """The host policy applies to the host Git connects to."""
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh"}, VCS_ALLOW_HOSTS={"example.com"}
        ):
            for url in (
                # Git percent-decodes the URL before looking for the host
                "ssh://internal.example%2f@example.com/repo.git",
                "ssh://internal.example:2222%2f@example.com/repo.git",
                "ssh://internal.example%3a2222%2F@example.com/repo.git",
                "ssh://internal.example%2F%40example.com/repo.git",
                "ssh://git@%5binternal.example:2222%5d@example.com/repo.git",
                "ssh://example.com%3a2222/repo.git",
                # Git ends the host at the path only
                "ssh://example.com?@internal.example/repo.git",
                "ssh://example.com#@internal.example:2222/repo.git",
                "example.com?@internal.example:repo.git",
                # Git accepts a bracketed host after any user name
                "ssh://example.com/user@[internal.example]:2222/repo.git",
                "ssh://example.com/repo.git?user@[internal.example]/repo.git",
                "git@example.com:path/user@[internal.example]:repo.git",
                # Git ends the host at the first colon
                "git@internal.example:user@example.com/repo.git",
                # Git does not read a port after a password
                "ssh://user:password@example.com:2222/repo.git",
                # Git does not ignore whitespace
                "ssh://exam\tple.com/repo.git",
                "ssh:/\t/example.com/repo.git",
                "ss\th://example.com/repo.git",
            ):
                with self.subTest(url=url), self.assertRaises(ValidationError):
                    validate_repo_url(url)

    def test_ssh_git_host(self) -> None:
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh"}, VCS_ALLOW_HOSTS={"example.com"}
        ):
            for url, port in (
                ("ssh://user%40corp@Example.com:2222/repo.git", 2222),
                ("ssh://user:password@example.com/user@internal.example", 22),
                ("ssh://example.com:/repo.git?ref=main#fragment", 22),
                ("git@example.com:user@internal.example/repo.git", 22),
                ("git@example.com:2222/repo.git", 22),
            ):
                with self.subTest(url=url):
                    target = resolve_repo_url(url)
                    assert target is not None
                    self.assertEqual(target.hostname, "example.com")
                    self.assertEqual(target.port, port)
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh"}, VCS_ALLOW_HOSTS={"2001:db8::1"}
        ):
            for url, port in (
                ("ssh://git@[2001:db8::1]:2222/repo.git", 2222),
                ("git@[2001:db8::1]:repo.git", 22),
                ("[2001:db8::1]:repo.git", 22),
            ):
                with self.subTest(url=url):
                    target = resolve_repo_url(url)
                    assert target is not None
                    self.assertEqual(target.hostname, "2001:db8::1")
                    self.assertEqual(target.port, port)

    def test_private(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            validate_repo_url("https://private.example/repo.git")
        self.assertIn("internal or non-public address", str(error.exception))

    def test_private_disabled(self) -> None:
        with (
            override_settings(
                VCS_ALLOW_SCHEMES={"https", "ssh"},
                VCS_RESTRICT_PRIVATE=False,
            ),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_repo_url("https://private.example/repo.git")

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_unresolved_rejected(self, mocked_getaddrinfo: Mock) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            self.assertRaises(ValidationError) as error,
        ):
            validate_repo_url("https://unresolved.example/repo.git")

        self.assertIn("Could not resolve the URL domain", str(error.exception))
        mocked_getaddrinfo.assert_called_once_with("unresolved.example", 30)

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_proxy_resolves_repository_hostname(self, mocked_getaddrinfo: Mock) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            patch.dict(
                os.environ,
                {"https_proxy": "http://proxy.example:8080"},
                clear=True,
            ),
        ):
            validate_repo_url("https://unresolved.example/repo.git")

        mocked_getaddrinfo.assert_not_called()

    def test_proxy_rejects_private_repository_address(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            patch.dict(
                os.environ,
                {"https_proxy": "http://proxy.example:8080"},
                clear=True,
            ),
            self.assertRaisesMessage(
                ValidationError,
                "internal or non-public address",
            ),
        ):
            validate_repo_url("https://127.0.0.1/repo.git")

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_unresolved_allowlisted_host(self, mocked_getaddrinfo: Mock) -> None:
        with override_settings(
            VCS_ALLOW_SCHEMES={"https", "ssh"},
            VCS_ALLOW_HOSTS={"unresolved.example"},
        ):
            validate_repo_url("https://unresolved.example/repo.git")

        mocked_getaddrinfo.assert_not_called()

    def test_private_allowlisted_host(self) -> None:
        with (
            override_settings(
                VCS_ALLOW_SCHEMES={"https", "ssh"},
                VCS_ALLOW_HOSTS={"private.example"},
            ),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
        ):
            validate_repo_url("https://private.example/repo.git")

    def test_private_allowlisted_host_additive(self) -> None:
        with override_settings(
            VCS_ALLOW_HOSTS=set(),
            VCS_ALLOW_SCHEMES={"https", "ssh"},
            VCS_PRIVATE_ALLOWLIST=[".internal.example"],
        ):
            target = resolve_repo_url("https://git.internal.example/repo.git")

        self.assertIsNotNone(target)
        assert target is not None
        self.assertFalse(target.requires_pinning)

    @patch(
        "weblate.utils.outbound._bounded_getaddrinfo",
        return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    def test_private_allowlist_preserves_public_hosts(
        self, mocked_getaddrinfo: Mock
    ) -> None:
        with override_settings(
            VCS_ALLOW_HOSTS=set(),
            VCS_ALLOW_SCHEMES={"https", "ssh"},
            VCS_PRIVATE_ALLOWLIST=["hg.internal.example"],
        ):
            target = resolve_repo_url("https://git.example/repo.git")

        self.assertIsNotNone(target)
        assert target is not None
        self.assertTrue(target.requires_pinning)
        self.assertEqual(target.addresses, ("93.184.216.34",))
        mocked_getaddrinfo.assert_called_once()

    def test_allow_hosts_filters_private_allowlist(self) -> None:
        with (
            override_settings(
                VCS_ALLOW_HOSTS={"git.example"},
                VCS_ALLOW_SCHEMES={"https", "ssh"},
                VCS_PRIVATE_ALLOWLIST=[".internal.example"],
            ),
            self.assertRaisesMessage(
                ValidationError,
                "Fetching VCS repository from hg.internal.example is not allowed.",
            ),
        ):
            validate_repo_url("https://hg.internal.example/repo")

    def test_private_ssh(self) -> None:
        with (
            override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"}),
            patch(
                "weblate.vcs.ssh.resolve_ssh_destination",
                return_value=("private.example", 22),
            ),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 22))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            validate_repo_url("git@private.example:repo.git")
        self.assertIn("internal or non-public address", str(error.exception))
