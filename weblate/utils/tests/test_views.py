# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import gzip
import tempfile
from io import BytesIO
from pathlib import Path
from threading import get_ident
from typing import TYPE_CHECKING, cast
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from asgiref.sync import async_to_sync
from django.middleware.gzip import GZipMiddleware
from django.test import RequestFactory, SimpleTestCase

from weblate.utils.files import resolve_path
from weblate.utils.responses import IncrementalFileResponse
from weblate.utils.views import (
    get_page_limit,
    iter_files,
    snapshot_file_response,
    zip_download,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from django.core.handlers.wsgi import WSGIRequest


def fake_request(page: str, limit: str) -> WSGIRequest:
    return RequestFactory().get("/", {"page": page, "limit": limit})


class PageLimitTest(TestCase):
    def test_defaults(self) -> None:
        self.assertEqual((1, 42), get_page_limit(fake_request("x", "x"), 42))

    def test_negative(self) -> None:
        self.assertEqual((1, 10), get_page_limit(fake_request("-1", "-1"), 42))

    def test_valid(self) -> None:
        self.assertEqual((33, 66), get_page_limit(fake_request("33", "66"), 42))


class ZipDownloadTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        # These direct helper calls have no request or database lifecycle to finish.
        self.enterContext(patch("django.http.response.signals.request_finished.send"))

    def test_nested_directory_limits_symlink_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            regular = Path(root, "regular.txt")
            regular.write_text("regular", encoding="utf-8")
            nested = Path(root)
            for _ in range(80):
                nested /= "a"
                nested.mkdir()
                (nested / "link.txt").symlink_to(regular)
            file = nested / "translation.txt"
            file.write_text("translation")

            with patch(
                "weblate.utils.views.resolve_path", wraps=resolve_path
            ) as resolve:
                files = set(iter_files([root], root))

        self.assertIn(str(regular), files)
        self.assertIn(str(file), files)
        self.assertEqual(len(files), 34)
        self.assertEqual(resolve.call_count, 33)

    def test_completed_archive_headers_and_contents(self) -> None:
        content = b"translation content" * 1000
        response = zip_download("", [], name="translations", extra={"cs.txt": content})
        self.addCleanup(response.close)

        self.assertTrue(response.streaming)
        # A real file descriptor ensures the archive is stored on disk.
        assert response.file_to_stream is not None
        self.assertGreaterEqual(response.file_to_stream.fileno(), 0)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="translations.zip"'
        )
        archive_content = b"".join(response)
        self.assertEqual(int(response["Content-Length"]), len(archive_content))
        with ZipFile(BytesIO(archive_content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.read("cs.txt"), content)

    def test_close_releases_temporary_file(self) -> None:
        for consume_chunk in (False, True):
            with self.subTest(consume_chunk=consume_chunk):
                response = zip_download("", [], extra={"cs.txt": b"translation" * 1000})
                self.addCleanup(response.close)
                snapshot = response.file_to_stream
                assert snapshot is not None
                if consume_chunk:
                    next(iter(response))
                self.assertFalse(snapshot.closed)

                response.close()

                self.assertTrue(snapshot.closed)

    def test_failure_releases_temporary_file(self) -> None:
        for target in (
            "IncrementalFileResponse",
            "ZipFile",
            "write_zip_files",
            "ZipFile._write_end_record",
        ):
            with (
                self.subTest(target=target),
                tempfile.TemporaryFile() as snapshot,
                patch(
                    "weblate.utils.views.tempfile.TemporaryFile", return_value=snapshot
                ),
                patch(
                    f"weblate.utils.views.{target}",
                    side_effect=OSError("archive failed"),
                ),
            ):
                with self.assertRaisesRegex(OSError, "archive failed"):
                    zip_download("", [])

                self.assertTrue(snapshot.closed)

    def test_archive_is_stable_after_source_changes(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            source = Path(root, "cs.txt")
            source.write_bytes(b"original translation")
            response = zip_download(root, [str(source)])
            self.addCleanup(response.close)
            source.write_bytes(b"changed translation")

        with ZipFile(BytesIO(b"".join(response))) as archive:
            self.assertEqual(archive.read("cs.txt"), b"original translation")


class IncrementalFileResponseTest(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.finished = self.enterContext(
            patch("django.http.response.signals.request_finished.send")
        )

    def test_synchronous_stream(self) -> None:
        source = BytesIO(b"firstsecond")
        response = IncrementalFileResponse(source)
        self.addCleanup(response.close)
        response.block_size = 5
        self.assertIs(response.file_to_stream, source)
        self.assertEqual(next(iter(response)), b"first")
        self.assertEqual(source.tell(), 5)

    async def test_first_chunk_and_disconnect(self) -> None:
        source = BytesIO(b"firstsecond")
        response = IncrementalFileResponse(source)
        self.addCleanup(response.close)
        response.block_size = 5
        threads = []

        def read(size: int) -> bytes:
            threads.append(get_ident())
            return BytesIO.read(source, size)

        with patch.object(source, "read", side_effect=read) as reader:
            stream = cast("AsyncGenerator[bytes, None]", aiter(response))
            self.assertEqual(await anext(stream), b"first")
            reader.assert_called_once_with(5)
            self.assertNotEqual(threads[0], get_ident())
            await stream.aclose()
            reader.assert_called_once()

        self.assertTrue(source.closed)
        self.finished.assert_not_called()

    async def test_read_error(self) -> None:
        source = BytesIO(b"data")
        response = IncrementalFileResponse(source)
        self.addCleanup(response.close)
        with (
            patch.object(source, "read", side_effect=OSError("read failed")),
            self.assertRaisesRegex(OSError, "read failed"),
        ):
            await anext(aiter(response))
        self.assertTrue(source.closed)

    async def test_empty_file(self) -> None:
        response = IncrementalFileResponse(BytesIO())
        self.addCleanup(response.close)
        self.assertEqual([chunk async for chunk in response], [])

    def test_snapshot_and_zip(self) -> None:
        async def consume(response: IncrementalFileResponse) -> bytes:
            handle = response.file_to_stream
            assert handle is not None
            stream = aiter(response)
            first = await anext(stream)
            self.assertEqual(handle.tell(), response.block_size)
            body = first + b"".join([chunk async for chunk in stream])
            self.assertTrue(handle.closed)
            return body

        content = b"original translation" * 1000
        with tempfile.TemporaryDirectory() as root:
            source = Path(root, "cs.txt")
            source.write_bytes(content)
            snapshot = snapshot_file_response(str(source), "text/plain")
            self.addCleanup(snapshot.close)
            archive = zip_download(root, [str(source)])
            self.addCleanup(archive.close)
            source.write_bytes(b"changed")

        for response in (snapshot, archive):
            with self.subTest(content_type=response["Content-Type"]):
                body = async_to_sync(consume)(response)
                self.assertEqual(len(body), int(response["Content-Length"]))
                if response is archive:
                    with ZipFile(BytesIO(body)) as downloaded:
                        self.assertEqual(downloaded.read("cs.txt"), content)
                else:
                    self.assertEqual(body, content)

    async def test_gzip(self) -> None:
        content = b"translation" * 1000
        response = IncrementalFileResponse(BytesIO(content))
        self.addCleanup(response.close)
        request = RequestFactory().get("/", HTTP_ACCEPT_ENCODING="gzip")
        GZipMiddleware(lambda _request: response).process_response(request, response)
        self.assertEqual(response["Content-Encoding"], "gzip")
        body = b"".join([chunk async for chunk in response])
        self.assertEqual(gzip.decompress(body), content)

    async def test_async_replacement(self) -> None:
        replacement = IncrementalFileResponse(BytesIO(b"replacement"))
        self.addCleanup(replacement.close)
        response = IncrementalFileResponse(BytesIO(b"original"))
        self.addCleanup(response.close)
        response.streaming_content = aiter(replacement)
        self.assertEqual([chunk async for chunk in response], [b"replacement"])
