# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import gzip
import os.path
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from base64 import b64encode
from shutil import which
from threading import get_ident
from time import sleep
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, patch

from asgiref.sync import async_to_sync
from django.db import connection
from django.http.request import HttpRequest
from django.http.response import HttpResponse, StreamingHttpResponse
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse

from weblate.auth.models import Permission, Role
from weblate.gitexport.models import get_export_url, update_all_components
from weblate.gitexport.views import (
    MAX_GIT_DEEPEN_NOT_LINES,
    MAX_GIT_NEGOTIATION_LINES,
    MAX_PRECHECK_PKT_LINES,
    GitBackendTimeoutError,
    GitHTTPBackendWrapper,
    GitStreamingHttpResponse,
    authenticate,
    decode_request_body,
    format_backend_error,
    get_wanted_revisions,
    has_missing_requested_revision,
)
from weblate.trans.models import Category, Component, Project
from weblate.trans.tests.test_models import BaseLiveServerTestCase
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.trans.tests.utils import RepoTestMixin, create_test_user
from weblate.utils.commands import get_clean_env

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from weblate.auth.models import AuthenticatedHttpRequest


def pkt_line(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


class GitAsyncStreamingTest(SimpleTestCase):
    def test_first_chunk_does_not_consume_backend(self) -> None:
        produced = []
        close_threads = []
        event_loop_thread = None

        def stream() -> Iterator[bytes]:
            for chunk in (b"first", b"second", b"third"):
                produced.append(chunk)
                yield chunk

        wrapper = Mock()
        wrapper.stream.side_effect = stream
        wrapper.close.side_effect = lambda: close_threads.append(get_ident())
        response = GitStreamingHttpResponse(wrapper)

        async def consume() -> None:
            nonlocal event_loop_thread
            event_loop_thread = get_ident()
            iterator = aiter(response)
            self.assertEqual(await anext(iterator), b"first")
            self.assertEqual(produced, [b"first"])
            await cast("AsyncGenerator[bytes, None]", iterator).aclose()

        async_to_sync(consume)()
        wrapper.close.assert_called()
        self.assertNotEqual(close_threads[0], event_loop_thread)

    def test_completed_stream_closes_backend(self) -> None:
        wrapper = Mock()
        wrapper.stream.return_value = iter((b"first", b"second"))
        response = GitStreamingHttpResponse(wrapper)

        async def consume() -> list[bytes]:
            return [chunk async for chunk in response]

        with patch("django.http.response.signals.request_finished.send") as finished:
            self.assertEqual(async_to_sync(consume)(), [b"first", b"second"])
            finished.assert_not_called()
            response.close()
        finished.assert_called_once()


class GitExportTest(ReusableViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        # We don't want standard Django authentication
        self.client.logout()

    def mark_component_shallow(self) -> None:
        with open(
            os.path.join(self.component.full_path, ".git", "shallow"),
            "a",
            encoding="ascii",
        ):
            pass

    def get_auth_string(self, code) -> str:
        encoded = b64encode(f"{self.user.username}:{code}".encode())
        return f"basic {encoded.decode('ascii')}"

    def test_authenticate_invalid(self) -> None:
        request = HttpRequest()
        self.assertFalse(authenticate(request, "foo"))

    def test_authenticate_missing(self) -> None:
        request = HttpRequest()
        self.assertFalse(authenticate(request, "basic "))

    def test_authenticate_basic_invalid(self) -> None:
        request = HttpRequest()
        self.assertFalse(authenticate(request, "basic fdsafds"))

    def test_authenticate_digest(self) -> None:
        request = HttpRequest()
        self.assertFalse(authenticate(request, "digest fdsafds"))

    def test_authenticate_wrong(self) -> None:
        request = HttpRequest()
        self.assertFalse(authenticate(request, self.get_auth_string("invalid")))

    def test_authenticate_basic(self) -> None:
        request = HttpRequest()
        self.assertTrue(
            authenticate(request, self.get_auth_string(self.user.auth_token.key))
        )

    def test_authenticate_inactive(self) -> None:
        self.user.is_active = False
        self.user.save()
        request = HttpRequest()
        self.assertFalse(
            authenticate(request, self.get_auth_string(self.user.auth_token.key))
        )

    def get_git_url(
        self, *, path: str = "info/refs", component: Component | None = None
    ):
        if component is None:
            component = self.component
        kwargs = {"git_request": path, "path": component.get_url_path()}
        return reverse("git-export", kwargs=kwargs)

    def test_update_components_prefetches_url_path(self) -> None:
        parent_category = self.create_category(self.project)
        child_category = Category.objects.create(
            project=self.project,
            name="Child category",
            slug="child-category",
            category=parent_category,
        )
        self.component.category = child_category
        self.component.save(update_fields=["category"])
        second = self.create_po(project=self.project, name="Second")
        second.category = child_category
        second.save(update_fields=["category"])
        expected = {
            component.pk: get_export_url(component)
            for component in (self.component, second)
        }
        for operation in (
            update_all_components,
            lambda: self.project.save(update_fields=["name"]),
        ):
            with self.subTest(operation=operation):
                components = Component.objects.filter(pk__in=expected)
                components.update(git_export="")
                with CaptureQueriesContext(connection) as queries:
                    operation()
                for query in queries:
                    sql = query["sql"]
                    self.assertNotIn(
                        'FROM "trans_category" WHERE "trans_category"."id" =', sql
                    )
                    # Project.save() itself loads its previous settings.
                    if operation is update_all_components:
                        self.assertNotIn(
                            'FROM "trans_project" WHERE "trans_project"."id" =', sql
                        )
                self.assertEqual(
                    dict(components.values_list("pk", "git_export")), expected
                )

    def test_git_root(self) -> None:
        response = self.client.get(self.get_git_url().replace("info/refs", ""))
        self.assertEqual(301, response.status_code)

    def test_git_info(self) -> None:
        response = self.client.get(
            self.get_git_url().replace("info/refs", "info/"), follow=True
        )
        self.assertEqual(404, response.status_code)

    def create_nested_repository(self, path: str) -> None:
        """Create files shaped like a bare repository, as upstream could commit."""
        nested = pathlib.Path(self.component.full_path, path)
        for name in ("objects", "refs"):
            (nested / name).mkdir(parents=True)
        (nested / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    def test_git_nested_path(self) -> None:
        nested = "info/a/b/c/d/e"
        self.create_nested_repository(nested)
        url = self.get_git_url()
        for method, path in (
            ("GET", "info/refs"),
            ("GET", "HEAD"),
            ("GET", "objects/info/packs"),
            ("GET", f"objects/00/{'0' * 38}"),
            ("POST", "git-upload-pack"),
            ("POST", "git-receive-pack"),
        ):
            with self.subTest(method=method, path=path):
                response = self.client.generic(
                    method, url.replace("info/refs", f"{nested}/{path}")
                )
                self.assertEqual(404, response.status_code)
        for path in ("info/refs/", "info/packs", "git-upload-pack-x"):
            with self.subTest(path=path):
                response = self.client.get(url.replace("info/refs", path), follow=True)
                self.assertEqual(404, response.status_code)

    def test_git_backend_ignores_working_tree(self) -> None:
        nested = "info/a/b/c/d/e"
        self.create_nested_repository(nested)
        request = self.get_request()
        request.META["QUERY_STRING"] = "service=git-upload-pack"
        wrapper = GitHTTPBackendWrapper(self.component, request, f"{nested}/info/refs")
        self.assertEqual(404, wrapper.get_response().status_code)

    def git_receive(self, **kwargs):
        return self.client.get(
            self.get_git_url(),
            {"service": "git-upload-pack"},
            CONTENT_TYPE="application/x-git-upload-pack-advertisement",
            **kwargs,
        )

    def test_redirect_link(self) -> None:
        linked = self.create_link_existing()
        response = self.client.get(
            self.get_git_url(component=linked),
            {"service": "git-upload-pack"},
            CONTENT_TYPE="application/x-git-upload-pack-advertisement",
        )
        self.assertRedirects(
            response,
            "/git/test/test/info/refs?service=git-upload-pack",
            status_code=301,
            fetch_redirect_response=False,
        )

    def test_redirect_link_requires_owner_permission(self) -> None:
        self.enable_acl()
        public_project = self.create_project(name="Public", slug="public")
        linked = self.create_link_existing(project=public_project)
        owner_url = self.get_git_url(component=self.component)

        for method, path in (("GET", "info/refs"), ("POST", "git-upload-pack")):
            with self.subTest(method=method, path=path):
                response = self.client.generic(
                    method, self.get_git_url(component=linked, path=path)
                )
                self.assertEqual(response.status_code, 401)
                self.assertNotIn("Location", response)
                self.assertNotIn(owner_url, response.content.decode())

        self.client.force_login(self.user)
        for method, path in (("GET", "info/refs"), ("POST", "git-upload-pack")):
            with self.subTest(method=method, path=path):
                response = self.client.generic(
                    method, self.get_git_url(component=linked, path=path)
                )
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("Location", response)
                self.assertNotIn(owner_url, response.content.decode())

        self.project.add_user(self.user, "VCS")
        self.user.clear_permissions_cache()
        response = self.client.get(self.get_git_url(component=linked))
        self.assertRedirects(
            response,
            owner_url,
            status_code=301,
            fetch_redirect_response=False,
        )

    def test_reject_push(self) -> None:
        self.component.push = "https://user:secret@example.com/upstream.git"
        self.component.save(update_fields=["push"])
        response = self.client.get(self.get_git_url(), {"service": "git-receive-pack"})
        self.assertContains(
            response, "https://example.com/upstream.git", status_code=403
        )
        self.assertNotContains(response, "user:secret@", status_code=403)

    def test_reject_push_post(self) -> None:
        self.component.push = "https://user:secret@example.com/upstream.git"
        self.component.save(update_fields=["push"])
        response = self.client.generic(
            "POST",
            self.get_git_url(path="git-receive-pack"),
            b"",
            CONTENT_TYPE="application/x-git-receive-pack-request",
        )
        self.assertContains(
            response, "https://example.com/upstream.git", status_code=403
        )
        self.assertNotContains(response, "user:secret@", status_code=403)

    def test_reject_push_no_url_leak_without_permission(self) -> None:
        self.component.push = "https://user:secret@example.com/upstream.git"
        self.component.save(update_fields=["push"])
        self.enable_acl()
        response = self.client.get(
            self.get_git_url(),
            {"service": "git-receive-pack"},
            headers={"authorization": self.get_auth_string(self.user.auth_token.key)},
        )
        self.assertEqual(404, response.status_code)
        self.assertNotIn("https://example.com/upstream.git", response.content.decode())
        self.assertNotIn("user:secret@", response.content.decode())

    @override_settings(
        BOT_PROTECTION_ENABLED=True,
        BOT_PROTECTION_CACHE_ALIAS="pow",
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "pow": {"BACKEND": "django.core.cache.backends.redis.RedisCache"},
        },
    )
    def test_bot_protection_preserves_git_authentication(self) -> None:
        self.enable_acl()
        with patch("weblate.gitexport.views.GitHTTPBackendWrapper") as backend:
            backend.return_value.get_response.return_value = HttpResponse(
                "Git response"
            )
            response = self.git_receive()
            self.assertEqual(response.status_code, 401)
            self.assertIn("Basic", response["WWW-Authenticate"])
            response = self.git_receive(
                HTTP_AUTHORIZATION=self.get_auth_string("invalid")
            )
            self.assertEqual(response.status_code, 401)
            backend.assert_not_called()
            self.project.add_user(self.user, "VCS")
            auth = self.get_auth_string(self.user.auth_token.key)
            response = self.git_receive(HTTP_AUTHORIZATION=auth)
            self.assertEqual(response.status_code, 200)
            with patch(
                "weblate.gitexport.views.is_shallow_checkout", return_value=False
            ):
                response = self.client.post(
                    self.get_git_url(path="git-upload-pack"),
                    data=b"0000",
                    content_type="application/x-git-upload-pack-request",
                    headers={"authorization": auth},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(backend.call_count, 2)
            self.assertNotIn("weblate_pow", self.client.cookies)

    @override_settings(
        BOT_PROTECTION_ENABLED=True,
        BOT_PROTECTION_CACHE_ALIAS="pow",
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "pow": {"BACKEND": "django.core.cache.backends.redis.RedisCache"},
        },
    )
    def test_bot_protection_preserves_login_catalog(self) -> None:
        response = self.client.get(reverse("js-catalog"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response["Content-Type"])
        self.assertContains(response, "django.gettext")
        self.assertNotIn("weblate_pow", self.client.cookies)

    def test_wrong_auth(self) -> None:
        response = self.git_receive(HTTP_AUTHORIZATION="foo")
        self.assertEqual(401, response.status_code)

    def test_unsupported_service(self) -> None:
        response = self.client.get(self.get_git_url(), {"service": "git-foo-pack"})
        self.assertEqual(403, response.status_code)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(response.content.decode(), "Unsupported Git service.\n")

    def test_compressed_upload_pack_uses_decoded_body(self) -> None:
        payload = b"0000"
        with (
            patch("weblate.gitexport.views.is_shallow_checkout", return_value=False),
            patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_class,
        ):
            wrapper_class.return_value.get_response.return_value = HttpResponse(
                status=204
            )
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                gzip.compress(payload),
                CONTENT_TYPE="application/x-git-upload-pack-request",
                HTTP_CONTENT_ENCODING="gzip",
            )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(wrapper_class.call_args.kwargs["body"], payload)

    def test_compressed_upload_pack_accepts_concatenated_members(self) -> None:
        payload = b"0000"
        with (
            patch("weblate.gitexport.views.is_shallow_checkout", return_value=False),
            patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_class,
        ):
            wrapper_class.return_value.get_response.return_value = HttpResponse(
                status=204
            )
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                gzip.compress(b"00") + gzip.compress(b"00"),
                CONTENT_TYPE="application/x-git-upload-pack-request",
                HTTP_CONTENT_ENCODING="gzip",
            )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(wrapper_class.call_args.kwargs["body"], payload)

    def test_compressed_upload_pack_limits_all_members(self) -> None:
        with (
            patch("weblate.gitexport.views.MAX_GIT_REQUEST_BODY_SIZE", 1024),
            patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_class,
        ):
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                gzip.compress(b"0" * 600) + gzip.compress(b"0" * 425),
                CONTENT_TYPE="application/x-git-upload-pack-request",
                HTTP_CONTENT_ENCODING="gzip",
            )
        self.assertEqual(response.status_code, 413)
        wrapper_class.assert_not_called()

    def test_compressed_upload_pack_limits_empty_members(self) -> None:
        with patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_class:
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                gzip.compress(b"") * 17,
                CONTENT_TYPE="application/x-git-upload-pack-request",
                HTTP_CONTENT_ENCODING="gzip",
            )
        self.assertEqual(response.status_code, 400)
        wrapper_class.assert_not_called()

    def test_compressed_upload_pack_rejects_expansion(self) -> None:
        with (
            patch("weblate.gitexport.views.MAX_GIT_REQUEST_BODY_SIZE", 1024),
            patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_class,
        ):
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                gzip.compress(b"0" * 1025),
                CONTENT_TYPE="application/x-git-upload-pack-request",
                HTTP_CONTENT_ENCODING="gzip",
            )
        self.assertEqual(response.status_code, 413)
        wrapper_class.assert_not_called()

    def test_compressed_upload_pack_rejects_truncated_stream(self) -> None:
        with patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_class:
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                gzip.compress(b"0000")[:-1],
                CONTENT_TYPE="application/x-git-upload-pack-request",
                HTTP_CONTENT_ENCODING="gzip",
            )
        self.assertEqual(response.status_code, 400)
        wrapper_class.assert_not_called()

    def test_upload_pack_bounds_backend_negotiation_work(self) -> None:
        want = pkt_line(b"want " + b"1" * 40 + b"\n")
        have = pkt_line(b"have " + b"2" * 40 + b"\n")
        deepen_not = pkt_line(b"deepen-not HEAD\n")
        cases = (
            (want + have * (MAX_GIT_NEGOTIATION_LINES - 1), 204),
            (want + have * MAX_GIT_NEGOTIATION_LINES, 413),
            (want + deepen_not * MAX_GIT_DEEPEN_NOT_LINES, 204),
            (want + deepen_not * (MAX_GIT_DEEPEN_NOT_LINES + 1), 413),
            (b"0000" * (MAX_GIT_NEGOTIATION_LINES + 1), 413),
        )
        for body, expected_status in cases:
            with (
                self.subTest(expected_status=expected_status, size=len(body)),
                patch(
                    "weblate.gitexport.views.is_shallow_checkout", return_value=False
                ),
                patch("weblate.gitexport.views.GitHTTPBackendWrapper") as backend,
            ):
                backend.return_value.get_response.return_value = HttpResponse(
                    status=204
                )
                response = self.client.generic(
                    "POST",
                    self.get_git_url(path="git-upload-pack"),
                    gzip.compress(body),
                    CONTENT_TYPE="application/x-git-upload-pack-request",
                    HTTP_CONTENT_ENCODING="gzip",
                )
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(backend.called, expected_status == 204)

    def test_request_decoder_preserves_plain_and_gzip_data(self) -> None:
        payload = b"0000"
        self.assertEqual(decode_request_body(payload, ""), payload)
        self.assertEqual(decode_request_body(gzip.compress(payload), "x-gzip"), payload)

    def test_git_receive(self) -> None:
        response = self.git_receive()
        self.assertContains(response, "refs/heads/main")

    @override_settings(REQUIRE_LOGIN=True)
    def test_git_receive_requires_login(self) -> None:
        with patch("weblate.gitexport.views.GitHTTPBackendWrapper") as backend:
            response = self.git_receive()
        self.assertEqual(response.status_code, 401)
        self.assertIn("Basic", response["WWW-Authenticate"])
        backend.assert_not_called()

    @override_settings(REQUIRE_LOGIN=True)
    def test_git_receive_accepts_basic_authentication(self) -> None:
        response = self.git_receive(
            HTTP_AUTHORIZATION=self.get_auth_string(self.user.auth_token.key)
        )
        self.assertContains(response, "refs/heads/main")

    def test_git_receive_error(self) -> None:
        response = self.git_receive(HTTP_X_WEBLATE_NO_EXPORT="1")
        self.assertEqual(404, response.status_code)

    def test_fetch_headers_waits_for_complete_header_block(self) -> None:
        class ChunkReader:
            def __init__(self, chunks: list[bytes]) -> None:
                self.chunks = chunks

            def read(self, _size: int = -1) -> bytes:
                return self.chunks.pop(0) if self.chunks else b""

        class FakeProcess:
            def __init__(self) -> None:
                self.stdin = SimpleNamespace()
                self.stdout = ChunkReader(
                    [b"Content-Type: text/plain\r\n", b"\r\nbody"]
                )
                self.stderr = ChunkReader([])

            def poll(self) -> None:
                return None

        class FakeSelector:
            def __init__(self, events: tuple[bool, ...] = (True, True)) -> None:
                self.events = iter(events)

            def select(self, timeout: float) -> list[tuple[SimpleNamespace, None]]:
                if not 0 < timeout <= 1:
                    raise AssertionError(timeout)
                return [(SimpleNamespace(data=next(self.events)), None)]

        request = self.get_request()
        request.method = "GET"
        process = FakeProcess()

        with (
            patch("weblate.gitexport.views.find_git_http_backend", return_value="git"),
            patch("weblate.gitexport.views.subprocess.Popen", return_value=process),
        ):
            wrapper = GitHTTPBackendWrapper(self.component, request, "info/refs")
        wrapper.selector = FakeSelector()  # type: ignore[assignment]

        wrapper.fetch_headers()

        self.assertEqual(
            # ruff: ignore[private-member-access]
            wrapper._headers,
            b"Content-Type: text/plain",
        )
        # ruff: ignore[private-member-access]
        self.assertEqual(wrapper._stdout, [b"body"])

        process.stdout = ChunkReader([b"Content-Type: text/plain\r\n\r\nbody"])
        process.stderr = ChunkReader([b"progress"])
        wrapper.selector = FakeSelector((False, True))  # type: ignore[assignment]
        wrapper._headers = None  # ruff: ignore[private-member-access]
        wrapper._stdout = []  # ruff: ignore[private-member-access]
        with (
            patch("weblate.gitexport.views.MAX_GIT_BACKEND_IDLE_SECONDS", 0.1),
            patch("weblate.gitexport.views.MAX_GIT_BACKEND_HEADER_SECONDS", 1),
            patch(
                "weblate.gitexport.views.monotonic",
                side_effect=[0, 0.08, 0.16, 0.24, 0.25],
            ),
        ):
            wrapper.fetch_headers()
        self.assertEqual(wrapper._stdout, [b"body"])  # ruff: ignore[private-member-access]

        process.stderr = ChunkReader([b"progress", b"progress"])
        wrapper.selector = FakeSelector((False, False))  # type: ignore[assignment]
        wrapper._headers = None  # ruff: ignore[private-member-access]
        wrapper._stdout = []  # ruff: ignore[private-member-access]
        with (
            patch("weblate.gitexport.views.MAX_GIT_BACKEND_IDLE_SECONDS", 0.1),
            patch("weblate.gitexport.views.MAX_GIT_BACKEND_HEADER_SECONDS", 0.2),
            patch(
                "weblate.gitexport.views.monotonic",
                side_effect=[0, 0.05, 0.06, 0.12, 0.13, 0.21],
            ),
            self.assertRaises(GitBackendTimeoutError),
        ):
            wrapper.fetch_headers()

    def test_git_backend_idle_timeout_stops_child(self) -> None:
        for headers in (False, True):
            with (
                self.subTest(headers=headers),
                tempfile.TemporaryDirectory() as testdir,
            ):
                script = pathlib.Path(testdir) / "backend"
                header_output = (
                    "printf 'Content-Type: text/plain\\r\\n\\r\\n'\n" if headers else ""
                )
                script.write_text(
                    "#!/bin/sh\n"
                    "sleep 10 &\n"
                    'echo "$!" > "$(dirname "$0")/child.pid"\n'
                    f"{header_output}wait\n"
                    'touch "$(dirname "$0")/completed"\n',
                    encoding="ascii",
                )
                script.chmod(0o755)
                request = self.get_request()
                request.method = "GET"
                with (
                    patch(
                        "weblate.gitexport.views.find_git_http_backend",
                        return_value=str(script),
                    ),
                    patch("weblate.gitexport.views.MAX_GIT_BACKEND_IDLE_SECONDS", 1),
                ):
                    wrapper = GitHTTPBackendWrapper(
                        self.component, request, "info/refs"
                    )
                    response = wrapper.get_response()
                    if headers:
                        self.assertEqual(response.status_code, 200)
                        if not isinstance(response, StreamingHttpResponse):
                            self.fail("Expected a streaming Git response")
                        self.assertEqual(b"".join(response), b"")
                    else:
                        self.assertEqual(response.status_code, 504)
                    self.assertIsNotNone(wrapper.process.poll())
                    self.assertFalse((pathlib.Path(testdir) / "completed").exists())
                child_pid = int((pathlib.Path(testdir) / "child.pid").read_text())
                ps_executable = which("ps")
                if ps_executable is None:
                    self.fail("ps is needed to verify Git backend descendants")
                for _ in range(50):
                    state = subprocess.run(
                        [ps_executable, "-o", "stat=", "-p", str(child_pid)],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=2,
                    ).stdout.strip()
                    # A zombie has already stopped; reaping belongs to its parent.
                    if not state or state.startswith("Z"):
                        break
                    sleep(0.02)
                else:
                    self.fail(f"Git backend descendant {child_pid} survived timeout")

    def test_git_backend_drains_output_while_writing_request(self) -> None:
        with tempfile.TemporaryDirectory() as testdir:
            script = pathlib.Path(testdir) / "backend"
            script.write_text(
                "#!/bin/sh\n"
                "printf 'Content-Type: application/octet-stream\\r\\n\\r\\n'\n"
                "dd if=/dev/zero bs=1024 count=256 2>/dev/null\n"
                "dd of=/dev/null bs=1024 count=256 2>/dev/null\n",
                encoding="ascii",
            )
            script.chmod(0o755)
            request = self.get_request()
            request.method = "POST"
            with (
                patch(
                    "weblate.gitexport.views.find_git_http_backend",
                    return_value=str(script),
                ),
                patch("weblate.gitexport.views.MAX_GIT_BACKEND_IDLE_SECONDS", 2),
            ):
                wrapper = GitHTTPBackendWrapper(
                    self.component, request, "git-upload-pack", body=b"x" * 262144
                )
                response = wrapper.get_response()
                if not isinstance(response, StreamingHttpResponse):
                    self.fail("Expected a streaming Git response")
                self.assertEqual(len(b"".join(response)), 262144)
                self.assertIsNotNone(wrapper.process.poll())

    def test_git_backend_close_handles_group_signal_denial(self) -> None:
        for returncode in (None, 0):
            with (
                self.subTest(returncode=returncode),
                patch(
                    "weblate.gitexport.views.find_git_http_backend", return_value="git"
                ),
                patch("weblate.gitexport.views.subprocess.Popen") as popen,
                patch("weblate.gitexport.views.os.killpg", side_effect=PermissionError),
            ):
                popen.return_value.poll.return_value = returncode
                wrapper = GitHTTPBackendWrapper(
                    self.component, self.get_request(), "info/refs"
                )
                wrapper.close()
                wrapper.close()
                popen.return_value.wait.assert_called_once()
                if returncode is None:
                    popen.return_value.kill.assert_called_once()
                else:
                    popen.return_value.kill.assert_not_called()

    def test_git_backend_receives_body_only_for_post(self) -> None:
        for method in ("GET", "HEAD", "POST"):
            with self.subTest(method=method):
                request = cast(
                    "AuthenticatedHttpRequest",
                    self.factory.generic(
                        method,
                        "/",
                        b"x" * 300_000,
                        content_type="application/octet-stream",
                    ),
                )
                request.user = self.user
                with (
                    patch(
                        "weblate.gitexport.views.find_git_http_backend",
                        return_value="git",
                    ),
                    patch("weblate.gitexport.views.subprocess.Popen") as popen,
                ):
                    wrapper = GitHTTPBackendWrapper(
                        self.component,
                        request,
                        "info/refs" if method != "POST" else "git-upload-pack",
                        body=b"decoded" if method == "POST" else None,
                    )
                popen.return_value.stdin.write.return_value = len(b"decoded")
                wrapper.send_body()
                if method == "POST":
                    popen.return_value.stdin.write.assert_called_once()
                    self.assertEqual(
                        bytes(popen.return_value.stdin.write.call_args.args[0]),
                        b"decoded",
                    )
                else:
                    popen.return_value.stdin.write.assert_not_called()
                popen.return_value.stdin.close.assert_called_once_with()

    def enable_acl(self) -> None:
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()

    def add_access_only_user(self) -> None:
        role = Role.objects.create(name="Git export access only")
        role.permissions.add(Permission.objects.get(codename="vcs.access"))
        self.project.defined_groups.get(name="VCS").roles.set([role])
        self.project.add_user(self.user, "VCS")

    def test_git_receive_acl_denied(self) -> None:
        self.enable_acl()
        response = self.git_receive()
        self.assertEqual(401, response.status_code)

    def test_git_receive_acl_auth(self) -> None:
        self.enable_acl()
        self.project.add_user(self.user, "VCS")
        response = self.git_receive(
            HTTP_AUTHORIZATION=self.get_auth_string(self.user.auth_token.key)
        )
        self.assertContains(response, "refs/heads/main")

    def test_git_receive_acl_auth_denied(self) -> None:
        self.enable_acl()
        response = self.git_receive(
            HTTP_AUTHORIZATION=self.get_auth_string(self.user.auth_token.key)
        )
        self.assertEqual(404, response.status_code)

    def test_get_export_url(self) -> None:
        self.assertEqual(
            "http://example.com/git/test/test/", get_export_url(self.component)
        )

    def test_reject_push_without_explicit_push_url(self) -> None:
        self.component.repo = "https://private.example/repo.git"
        self.component.push = ""
        self.component.save(update_fields=["repo", "push"])
        response = self.client.get(self.get_git_url(), {"service": "git-receive-pack"})
        self.assertContains(
            response,
            "Push to the upstream repository instead.",
            status_code=403,
        )
        self.assertNotContains(response, "private.example", status_code=403)

    def test_reject_push_no_url_leak_without_vcs_view(self) -> None:
        self.component.push = "https://user:secret@example.com/upstream.git"
        self.component.save(update_fields=["push"])
        self.enable_acl()
        self.add_access_only_user()
        response = self.client.get(
            self.get_git_url(),
            {"service": "git-receive-pack"},
            headers={"authorization": self.get_auth_string(self.user.auth_token.key)},
        )
        self.assertContains(
            response,
            "Push to the upstream repository instead.",
            status_code=403,
        )
        self.assertNotContains(
            response, "https://example.com/upstream.git", status_code=403
        )
        self.assertNotContains(response, "user:secret@", status_code=403)

    def test_missing_revision_error_message(self) -> None:
        self.component.repo = "https://user:secret@example.com/upstream.git"
        message = format_backend_error(
            self.component,
            "fatal: git upload-pack: not our ref deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            can_view=True,
        )

        self.assertIn("Fetch it from the upstream repository first", message)
        self.assertIn("https://example.com/upstream.git", message)
        self.assertNotIn("user:secret@", message)

    def test_generic_backend_error_is_sanitized(self) -> None:
        self.component.push = "https://user:secret@example.com/upstream.git"
        message = format_backend_error(
            self.component,
            "fatal: unable to access "
            "'https://user:secret@example.com/upstream.git': "
            "Could not resolve host: internal.example.net\n"
            f"{self.component.full_path}/.git/index.lock",
            can_view=True,
        )

        self.assertIn("repository URL", message)
        self.assertIn("Could not resolve host: ...", message)
        self.assertNotIn("user:secret@", message)
        self.assertNotIn(self.component.full_path, message)

    def test_missing_revision_error_message_without_vcs_view(self) -> None:
        self.component.repo = "https://private.example/repo.git"
        message = format_backend_error(
            self.component,
            "fatal: git upload-pack: not our ref deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            can_view=False,
        )

        self.assertIn("Fetch it from the upstream repository first.", message)
        self.assertNotIn("private.example", message)

    def test_detect_missing_requested_revision(self) -> None:
        self.mark_component_shallow()
        body = (
            pkt_line(
                b"want deadbeefdeadbeefdeadbeefdeadbeefdeadbeef multi_ack_detailed\n"
            )
            + b"0000"
        )

        self.assertTrue(has_missing_requested_revision(self.component, body))

    def test_ignore_missing_requested_have(self) -> None:
        self.mark_component_shallow()
        present_revision = self.component.repository.execute(
            ["rev-parse", "HEAD"],
            remote_op="none",
            needs_lock=False,
        ).strip()
        body = (
            pkt_line(f"have {present_revision}\n".encode("ascii"))
            + pkt_line(b"have deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n")
            + b"0000"
        )

        self.assertFalse(has_missing_requested_revision(self.component, body))

    def test_ignore_missing_requested_have_with_present_want(self) -> None:
        self.mark_component_shallow()
        present_revision = self.component.repository.execute(
            ["rev-parse", "HEAD"],
            remote_op="none",
            needs_lock=False,
        ).strip()
        body = (
            pkt_line(f"want {present_revision}\n".encode("ascii"))
            + pkt_line(b"have deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n")
            + b"0000"
        )

        self.assertFalse(has_missing_requested_revision(self.component, body))

    def test_stop_parsing_after_initial_want_block(self) -> None:
        present_revision = self.component.repository.execute(
            ["rev-parse", "HEAD"],
            remote_op="none",
            needs_lock=False,
        ).strip()
        body = (
            pkt_line(f"want {present_revision}\n".encode("ascii"))
            + pkt_line(b"deepen 1\n")
            + b"".join(
                pkt_line(b"have deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n")
                for _ in range(MAX_PRECHECK_PKT_LINES + 1)
            )
            + b"0000"
        )

        self.assertEqual(get_wanted_revisions(body), [present_revision])

    def test_limit_precheck_pkt_lines(self) -> None:
        body = (
            b"".join(
                pkt_line(b"have deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n")
                for _ in range(MAX_PRECHECK_PKT_LINES + 1)
            )
            + b"0000"
        )

        self.assertIsNone(get_wanted_revisions(body))

    def test_skip_missing_revision_precheck_for_non_shallow_checkout(self) -> None:
        body = (
            pkt_line(
                b"want deadbeefdeadbeefdeadbeefdeadbeefdeadbeef multi_ack_detailed\n"
            )
            + b"0000"
        )

        with (
            patch("weblate.gitexport.views.is_shallow_checkout", return_value=False),
            patch.object(self.component.repository, "execute") as execute,
        ):
            self.assertFalse(has_missing_requested_revision(self.component, body))

        execute.assert_not_called()

    def test_missing_revision_precheck_response(self) -> None:
        self.mark_component_shallow()
        Component.objects.filter(pk=self.component.pk).update(
            repo="https://user:secret@example.com/upstream.git"
        )
        body = (
            pkt_line(
                b"want deadbeefdeadbeefdeadbeefdeadbeefdeadbeef multi_ack_detailed\n"
            )
            + b"0000"
        )

        response = self.client.generic(
            "POST",
            self.get_git_url(path="git-upload-pack"),
            body,
            CONTENT_TYPE="application/x-git-upload-pack-request",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/x-git-upload-pack-result",
        )
        self.assertIn(
            b"ERR The requested revision is not available in Weblate's local Git "
            b"checkout. Fetch it from the upstream repository first: "
            b"https://example.com/upstream.git",
            response.content,
        )
        self.assertTrue(response.content.endswith(b"0000"))
        self.assertNotIn(b"user:secret@", response.content)

    def test_missing_revision_precheck_reads_compressed_body(self) -> None:
        self.mark_component_shallow()
        body = pkt_line(b"want deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n") + b"0000"
        response = self.client.generic(
            "POST",
            self.get_git_url(path="git-upload-pack"),
            gzip.compress(body),
            CONTENT_TYPE="application/x-git-upload-pack-request",
            HTTP_CONTENT_ENCODING="gzip",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ERR The requested revision is not available", response.content)
        self.assertEqual(
            response["Content-Type"], "application/x-git-upload-pack-result"
        )

    def test_missing_have_does_not_short_circuit_upload_pack(self) -> None:
        self.mark_component_shallow()
        present_revision = self.component.repository.execute(
            ["rev-parse", "HEAD"],
            remote_op="none",
            needs_lock=False,
        ).strip()
        body = (
            pkt_line(f"want {present_revision}\n".encode("ascii"))
            + pkt_line(b"have deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n")
            + b"0000"
        )

        with patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_cls:
            wrapper = wrapper_cls.return_value
            wrapper.get_response.return_value = HttpResponse(status=204)
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                body,
                CONTENT_TYPE="application/x-git-upload-pack-request",
            )

        self.assertEqual(response.status_code, 204)
        wrapper_cls.assert_called_once()

    def test_skip_missing_revision_precheck_in_view_for_non_shallow_checkout(
        self,
    ) -> None:
        with (
            patch("weblate.gitexport.views.is_shallow_checkout", return_value=False),
            patch("weblate.gitexport.views.get_precheck_failure_reason") as precheck,
            patch("weblate.gitexport.views.GitHTTPBackendWrapper") as wrapper_cls,
        ):
            wrapper = wrapper_cls.return_value
            wrapper.get_response.return_value = HttpResponse(status=204)
            response = self.client.generic(
                "POST",
                self.get_git_url(path="git-upload-pack"),
                b"",
                CONTENT_TYPE="application/x-git-upload-pack-request",
            )

        self.assertEqual(response.status_code, 204)
        precheck.assert_not_called()


class GitCloneTest(BaseLiveServerTestCase, RepoTestMixin):
    """Integration tests using git to clone the repo."""

    acl = True
    clone_depth = 0

    def create_export_component(self) -> Component:
        return self.create_component()

    def setUp(self) -> None:
        super().setUp()
        self.clone_test_repos()
        depth_override = override_settings(VCS_CLONE_DEPTH=self.clone_depth)
        depth_override.enable()
        self.addCleanup(depth_override.disable)
        self.component = self.create_export_component()
        self.component.project.access_control = Project.ACCESS_PRIVATE
        self.component.project.save()
        self.user = create_test_user()

    def get_export_url(self) -> str:
        return (
            get_export_url(self.component)
            .replace("http://example.com", self.live_server_url)
            .replace(
                "http://",
                f"http://{self.user.username}:{self.user.auth_token.key}@",
            )
        )

    def git_command(self, *args: str) -> list[str]:
        # Disable auto-maintenance so temporary clone cleanup does not race
        # detached git housekeeping subprocesses.
        return [
            "git",
            "-c",
            "maintenance.auto=0",
            "-c",
            "gc.auto=0",
            "-c",
            "protocol.http.allow=always",
            # Do not invoke macOS Keychain or other machine credential helpers.
            "-c",
            "credential.helper=",
            # The live server is local and must not use an environment proxy.
            "-c",
            "http.proxy=",
            *args,
        ]

    @staticmethod
    def git_environment() -> dict[str, str]:
        return get_clean_env({"GIT_TERMINAL_PROMPT": "0"})

    def clone_export(self, testdir: str) -> tuple[int, str]:
        process = subprocess.run(
            self.git_command("clone", self.get_export_url()),
            cwd=testdir,
            env=self.git_environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            shell=False,
            text=True,
            check=False,
            timeout=60,
        )
        return process.returncode, process.stdout

    def test_clone(self) -> None:
        with tempfile.TemporaryDirectory() as testdir:
            if self.acl:
                self.component.project.add_user(self.user, "VCS")
            retcode, output = self.clone_export(testdir)

        check = self.assertEqual if self.acl else self.assertNotEqual
        check(retcode, 0, f"Failed: {output}")


class GitCloneFailTest(GitCloneTest):
    acl = False


class GitCloneShallowTest(GitCloneTest):
    clone_depth = 1

    def test_clone(self) -> None:
        self.assertTrue(
            os.path.exists(os.path.join(self.component.full_path, ".git", "shallow"))
        )
        super().test_clone()

    def create_export_commit(self) -> str:
        filename = "export-test.txt"
        pathlib.Path(os.path.join(self.component.full_path, filename)).write_text(
            "export\n",
            encoding="utf-8",
        )
        with self.component.repository.lock:
            self.component.repository.commit("Test export change", files=[filename])
        return self.component.repository.execute(
            ["rev-parse", "HEAD"],
            remote_op="none",
            needs_lock=False,
        ).strip()

    def advance_upstream_history(self, commit_count: int = 40) -> None:
        with tempfile.TemporaryDirectory() as testdir:
            subprocess.check_call(
                self.git_command("clone", self.component.repo, "upstream"),
                cwd=testdir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
            )
            upstream_dir = os.path.join(testdir, "upstream")
            subprocess.check_call(
                self.git_command("config", "user.name", "Test"),
                cwd=upstream_dir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
            )
            subprocess.check_call(
                self.git_command("config", "user.email", "test@example.com"),
                cwd=upstream_dir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
            )

            history_path = pathlib.Path(upstream_dir, "upstream-history.txt")
            for number in range(commit_count):
                previous = (
                    history_path.read_text(encoding="utf-8")
                    if history_path.exists()
                    else ""
                )
                history_path.write_text(
                    f"{previous}{number}\n",
                    encoding="utf-8",
                )
                subprocess.check_call(
                    self.git_command("add", history_path.name),
                    cwd=upstream_dir,
                    env=self.git_environment(),
                    shell=False,
                    timeout=60,
                )
                subprocess.check_call(
                    self.git_command("commit", "-m", f"upstream {number}"),
                    cwd=upstream_dir,
                    env=self.git_environment(),
                    shell=False,
                    timeout=60,
                )

            subprocess.check_call(
                self.git_command("push", "origin", self.component.branch),
                cwd=upstream_dir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
            )

    def test_fetch_from_upstream_clone_with_newer_local_history(self) -> None:
        self.component.project.add_user(self.user, "VCS")
        export_revision = self.create_export_commit()
        self.advance_upstream_history()

        with tempfile.TemporaryDirectory() as testdir:
            subprocess.check_call(
                self.git_command("clone", self.component.repo, "existing"),
                cwd=testdir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
            )
            existing_dir = os.path.join(testdir, "existing")
            subprocess.check_call(
                self.git_command("remote", "add", "weblate", self.get_export_url()),
                cwd=existing_dir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
            )
            process = subprocess.run(
                self.git_command("fetch", "weblate"),
                cwd=existing_dir,
                env=self.git_environment(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                shell=False,
                timeout=60,
                text=True,
                check=False,
            )
            self.assertEqual(process.returncode, 0, process.stdout)
            fetched_revision = subprocess.check_output(
                self.git_command("rev-parse", "FETCH_HEAD"),
                cwd=existing_dir,
                env=self.git_environment(),
                shell=False,
                timeout=60,
                text=True,
            ).strip()

        self.assertEqual(fetched_revision, export_revision)
