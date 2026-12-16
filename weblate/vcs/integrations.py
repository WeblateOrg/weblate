# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING

from weblate.vcs.base import RepositoryRedirectError

if TYPE_CHECKING:
    from weblate.trans.models import Component

logger = logging.getLogger(__name__)


def get_git_basic_auth_header(username: str, token: str) -> str:
    """Return an HTTP Basic auth header value for Git HTTPS operations."""
    auth = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
    return f"Authorization: Basic {auth}"


def retarget_integration_component(component: Component, clone_url: str) -> bool:
    """Point a component to the current URL of its moved repository."""
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.tasks import perform_update

    old_url = component.repo
    if not component.persist_repository_redirect(
        "repo", RepositoryRedirectError(old_url, clone_url, 301)
    ):
        logger.warning(
            "Could not retarget component %s from %s to %s",
            component.full_slug,
            old_url,
            clone_url,
        )
        return False
    logger.info(
        "Retargeted component %s from %s to %s",
        component.full_slug,
        old_url,
        clone_url,
    )
    # Fetch from the new location, a successful update also clears the
    # alerts left by the failures against the old one
    perform_update.delay("Component", component.pk, auto=True)
    return True
