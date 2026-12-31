# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared fixtures for tests with mocked external services."""

from __future__ import annotations

import socket
from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import patch

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence


type AddressInfo = tuple[
    socket.AddressFamily,
    socket.SocketKind,
    int,
    str,
    tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
]


@contextmanager
def mock_dns(
    *hosts: str, unresolved_hosts: Sequence[str] = ()
) -> Generator[None, None, None]:
    """Resolve selected fixture hosts to a public address or report them missing."""
    original_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(
        host: str, port: str | int | None, *args: int, **kwargs: int
    ) -> Sequence[AddressInfo]:
        if host in unresolved_hosts:
            msg = "Name or service not known"
            raise socket.gaierror(socket.EAI_NONAME, msg)
        if host in hosts:
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", 443),
                )
            ]
        return original_getaddrinfo(host, port, *args, **kwargs)

    with (
        patch("weblate.utils.outbound.socket.getaddrinfo", new=getaddrinfo),
        patch(
            "weblate.utils.outbound._bounded_getaddrinfo",
            side_effect=lambda host, _timeout: getaddrinfo(host, None),
        ),
    ):
        yield
