# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from asgiref.sync import sync_to_async
from django.http import FileResponse

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator


class IncrementalFileResponse(FileResponse):
    """Stream files under ASGI without Django's synchronous iterator buffering."""

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        # Middleware such as gzip can replace the original file iterator.
        if self.is_async:
            async for part in super().__aiter__():
                yield part
            return

        stream = cast("Iterator[bytes]", self.streaming_content)

        @sync_to_async(thread_sensitive=True)
        def read_chunk() -> bytes | None:
            return next(stream, None)

        try:
            while (chunk := await read_chunk()) is not None:
                yield chunk
        finally:
            # Release the file on disconnect or read failure. Django owns
            # response.close() and the associated request_finished signal.
            if self.file_to_stream is not None:
                await sync_to_async(self.file_to_stream.close, thread_sensitive=True)()
