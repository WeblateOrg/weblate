# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from weblate.accounts import avatar
from weblate.utils.tests.network import mock_dns
from weblate.utils.version import VERSION_BASE, Release

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture(scope="session", autouse=True)  # ruff: ignore[pytest-fixture-autouse]
def offline_placeholder_dns() -> Iterator[None]:
    """Keep the placeholder project and repository host unresolvable."""
    with mock_dns(unresolved_hosts=("nonexisting.weblate.org",)):
        yield


@pytest.fixture(scope="session", autouse=True)  # ruff: ignore[pytest-fixture-autouse]
def offline_version_check() -> Iterator[None]:
    """Supply a local release for deployment checks that would query PyPI."""
    release = Release(VERSION_BASE, datetime(2000, 1, 1, tzinfo=UTC))
    with patch("weblate.utils.apps.get_latest_version", return_value=release):
        yield


@pytest.fixture(scope="session", autouse=True)  # ruff: ignore[pytest-fixture-autouse]
def offline_avatar_downloads() -> Iterator[Callable[[str, str, int], bytes]]:
    """Serve bundled avatars for user requests and deployment checks."""
    download_avatar_image = avatar.download_avatar_image

    def bundled_avatar(_email: str, _username: str, size: int) -> bytes:
        return avatar.get_fallback_avatar(size)

    with (
        patch("weblate.accounts.avatar.download_avatar_image", new=bundled_avatar),
        patch("weblate.accounts.apps.download_avatar_image", new=bundled_avatar),
    ):
        yield download_avatar_image
