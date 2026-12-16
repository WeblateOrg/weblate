# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync

from weblate.utils.celery import app
from weblate.vcs.github import GitHubInstallation
from weblate.vcs.gitlab import GITLAB_ERRORS, GitLabInstallation
from weblate.vcs.pending import cleanup_pending_github_installations

if TYPE_CHECKING:
    from celery import Celery


logger = logging.getLogger(__name__)


@app.task(trail=False)
def cleanup_pending_installations() -> None:
    """Remove expired pending code-hosting installation webhook payloads."""
    cleanup_pending_github_installations()


@app.task(trail=False)
def refresh_github_installation(pk: int) -> None:
    """Refresh repositories of a connected GitHub account."""
    try:
        installation = GitHubInstallation.objects.get(pk=pk)
    except GitHubInstallation.DoesNotExist:
        return
    async_to_sync(installation.refresh_repositories)()


@app.task(trail=False)
def maintain_gitlab_installation(pk: int) -> None:
    installation = GitLabInstallation.objects.filter(
        pk=pk, enabled=True, gitlab_credential__status="active"
    ).first()
    if installation:
        try:
            installation.refresh_repositories(rotate=True)
        except GITLAB_ERRORS as error:
            # HTTP errors can include sensitive URLs and response data.
            logger.warning(
                "GitLab refresh failed for installation %s on %s (%s)",
                pk,
                installation.hostname,
                type(error).__name__,
            )
            installation.alert()


@app.task(trail=False)
def maintain_gitlab() -> None:
    for pk in (
        GitLabInstallation.objects.filter(
            enabled=True, gitlab_credential__status="active"
        )
        .values_list("pk", flat=True)
        .iterator()
    ):
        maintain_gitlab_installation.delay(pk)


@app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs: object) -> None:
    sender.add_periodic_task(86400, maintain_gitlab.s(), name="maintain-gitlab")
    sender.add_periodic_task(
        15 * 60,
        cleanup_pending_installations.s(),
        name="cleanup-pending-installations",
    )
