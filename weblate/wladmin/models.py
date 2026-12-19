# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, ClassVar, TypedDict, cast
from urllib.parse import urlencode, urljoin

import dateutil.parser
from appconf import AppConf
from django.conf import settings
from django.contrib.admin import ModelAdmin, display
from django.core.cache import cache
from django.core.checks import run_checks
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy

from weblate.auth.models import User
from weblate.metrics.models import Metric
from weblate.metrics.wrapper import MetricsWrapper
from weblate.trans.models import Component, Project
from weblate.utils.backup import (
    BackupError,
    backup,
    cleanup,
    get_paper_key,
    initialize,
    make_password,
    prune,
)
from weblate.utils.const import SUPPORT_STATUS_CACHE_KEY
from weblate.utils.requests import fetch_url
from weblate.utils.site import get_site_url
from weblate.utils.stats import GlobalStats
from weblate.utils.validators import validate_backup_path
from weblate.vcs.ssh import ensure_ssh_key

if TYPE_CHECKING:
    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.utils.backup import (
        BorgResult,
    )
    from weblate.workspaces.models import WorkspaceQuerySet


class SecurityScan(models.Model):
    """Credential-free state of an account security operation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    filename = models.CharField(max_length=255, blank=True, default="")
    operation = models.CharField(max_length=20, default="validate")
    finding_type = models.CharField(max_length=50, default="leaked-password")
    state = models.CharField(max_length=20, default="pending", db_index=True)
    created = models.DateTimeField(default=timezone.now)
    completed = models.DateTimeField(null=True)
    processed = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    summary = models.JSONField(default=dict)
    error = models.TextField(default="")

    def __str__(self) -> str:
        return f"{self.operation}: {self.pk}"

    def get_absolute_url(self) -> str:
        parameter = (
            "scan"
            if self.operation in {"validate", "legacy-email-check"}
            else "operation"
        )
        return f"{reverse('manage-security')}?{urlencode({parameter: self.pk})}"

    def get_state_display(self) -> str:
        return str(
            {
                "configuring": gettext_lazy("Configuring"),
                "pending": gettext_lazy("Pending"),
                "running": gettext_lazy("Running"),
                "completed": gettext_lazy("Completed"),
                "failed": gettext_lazy("Failed"),
            }.get(self.state, self.state)
        )

    @property
    def matching_rows(self) -> int | None:
        return self.summary.get("matched", 0 if self.state == "completed" else None)

    @property
    def affected_accounts(self) -> int | None:
        return self.summary.get("accounts", 0 if self.state == "completed" else None)

    @property
    def progress(self) -> int:
        if self.state == "completed":
            return 100
        return min(99, self.processed * 100 // self.total) if self.total else 0


class SecurityFinding(models.Model):
    """A typed account security issue, without authentication secrets."""

    if TYPE_CHECKING:
        type_label: object
        display_matches: list[dict]
        match_count: int

    class Status(models.TextChoices):
        OPEN = "open", gettext_lazy("Open")
        RESOLVED = "resolved", gettext_lazy("Resolved")
        DISMISSED = "dismissed", gettext_lazy("Dismissed")

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    finding_type = models.CharField(max_length=50)
    key = models.CharField(max_length=64)
    evidence = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=Status, default=Status.OPEN)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)
    handled_at = models.DateTimeField(null=True)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["user", "finding_type", "key"], name="security_finding_identity"
            ),
        ]
        indexes: ClassVar = [models.Index(fields=["status", "finding_type"])]

    def __str__(self) -> str:
        return f"{self.finding_type}: {self.user_id}"


class SecurityFindingEvent(models.Model):
    finding = models.ForeignKey(
        SecurityFinding, on_delete=models.CASCADE, related_name="events"
    )
    scan = models.ForeignKey(SecurityScan, on_delete=models.CASCADE)
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=20)
    timestamp = models.DateTimeField(default=timezone.now)
    reason = models.CharField(max_length=50, default="")
    evidence = models.JSONField(default=dict)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["finding", "scan", "action"],
                name="security_finding_event_identity",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action}: {self.finding_id}"

    def get_action_display(self) -> str:
        return str(
            {
                "detected": gettext_lazy("Detected"),
                "resolved": gettext_lazy("Resolved"),
                "dismissed": gettext_lazy("Dismissed"),
            }.get(self.action, self.action)
        )

    def get_reason_display(self) -> str:
        return str(
            {
                "dismissed": gettext_lazy("Dismissed by administrator"),
                "email-cleanup": gettext_lazy("Lookalike e-mail identity removed"),
                "email-already-changed": gettext_lazy(
                    "E-mail identity already changed"
                ),
                "password-reset": gettext_lazy("Password reset"),
                "password-changed": gettext_lazy("Password already changed"),
            }.get(self.reason, self.reason)
        )


class WeblateConf(AppConf):
    BACKGROUND_ADMIN_CHECKS = True

    class Meta:
        prefix = ""


def get_support_url(path: str = "api/support/") -> str:
    return urljoin(f"{settings.SUPPORT_API_URL.rstrip('/')}/", path.lstrip("/"))


class WeblateModelAdmin(ModelAdmin):
    """Customized Model Admin object."""

    delete_confirmation_template = "wladmin/delete_confirmation.html"
    delete_selected_confirmation_template = "wladmin/delete_selected_confirmation.html"
    workspace_display_field: str | None = None

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if self.workspace_display_field is None:
            return queryset

        from weblate.workspaces.models import Workspace  # ruff: ignore[import-outside-top-level]

        return queryset.annotate(
            _workspace_display_name=Workspace.objects.display_name_for(
                f"{self.workspace_display_field}_id"
            )
        )

    @display(description=gettext_lazy("Workspace"), ordering="_workspace_display_name")
    def workspace_label(self, obj) -> str | None:
        return obj._workspace_display_name  # ruff: ignore[private-member-access]

    def formfield_for_foreignkey(self, db_field, request, **kwargs: object):
        from weblate.utils.forms import WorkspaceChoiceField  # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import Workspace  # ruff: ignore[import-outside-top-level]

        if db_field.remote_field.model is Workspace:
            queryset = cast("WorkspaceQuerySet | None", kwargs.get("queryset"))
            if queryset is None:
                queryset = Workspace.objects.using(
                    cast("str | None", kwargs.get("using"))
                )
            kwargs["queryset"] = queryset.with_display_names().order_by_display_name()
            kwargs["form_class"] = WorkspaceChoiceField
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ConfigurationErrorManager(models.Manager["ConfigurationError"]):
    def configuration_health_check(self, checks=None) -> None:
        # Run deployment checks if needed
        if checks is None:
            checks = run_checks(include_deployment_checks=True)
        checks_dict = {check.id: check for check in checks}
        critical_checks = {
            "weblate.E002",
            "weblate.E003",
            "weblate.E007",
            "weblate.E009",
            "weblate.E012",
            "weblate.E013",
            "weblate.E014",
            "weblate.E015",
            "weblate.E017",
            "weblate.E018",
            "weblate.E019",
            "weblate.C023",
            "weblate.C029",
            "weblate.C030",
            "weblate.C031",
            "weblate.C032",
            "weblate.E034",
            "weblate.C035",
            "weblate.C036",
            "weblate.C037",
            "weblate.C038",
            "weblate.C040",
            "weblate.C041",
            "weblate.E006",
            "weblate.C044",
            "weblate.C045",
            "weblate.C047",
            "weblate.C051",
            "weblate.W052",
        }
        retired_checks = {
            "weblate.C046",
        }
        removals = []
        existing = {error.name: error for error in self.all()}

        for check_id in critical_checks:
            if check_id in checks_dict:
                check = checks_dict[check_id]
                if check_id in existing:
                    error = existing[check_id]
                    if error.message != check.msg:
                        error.message = check.msg
                        error.save(update_fields=["message"])
                else:
                    self.create(name=check_id, message=check.msg)
            elif check_id in existing:
                removals.append(check_id)

        removals.extend(retired_checks.intersection(existing))

        if removals:
            self.filter(name__in=removals).delete()


class ConfigurationError(models.Model):
    name = models.CharField(unique=True, max_length=150)
    message = models.TextField()
    timestamp = models.DateTimeField(default=timezone.now)
    ignored = models.BooleanField(default=False, db_index=True)

    objects = ConfigurationErrorManager()

    class Meta:
        required_db_vendor = "postgresql"
        indexes: ClassVar = [
            models.Index(fields=["ignored", "timestamp"]),
        ]
        verbose_name = "Configuration error"
        verbose_name_plural = "Configuration errors"

    def __str__(self) -> str:
        return self.name


SUPPORT_NAMES = {
    # Translators: The Weblate server has no paid support by the Weblate team
    "community": gettext_lazy("Community support"),
    # Translators: The Weblate server is hosted by the Weblate team
    "hosted": gettext_lazy("Hosted service"),
    # Translators: The Weblate server has paid support from the Weblate team
    "basic": gettext_lazy("Basic self-hosted support"),
    # Translators: The Weblate server has extended support from the Weblate team
    "extended": gettext_lazy("Extended self-hosted support"),
    # Translators: The Weblate server has premium support from the Weblate team
    "premium": gettext_lazy("Premium self-hosted support"),
}


class SupportStatusManager(models.Manager["SupportStatus"]):
    def unlink(self) -> None:
        self.filter(enabled=True).update(discoverable=False, enabled=False)
        cache.delete(SUPPORT_STATUS_CACHE_KEY)

    def get_current(self, *, for_update: bool = False) -> SupportStatus:
        base = self.filter(enabled=True)
        if for_update:
            base = base.select_for_update()
        try:
            return base.latest("expiry")
        except SupportStatus.DoesNotExist:
            return SupportStatus(name="community", enabled=False)


class SupportStatus(models.Model):
    name = models.CharField(max_length=150)
    secret = models.CharField(max_length=400)
    expiry = models.DateTimeField(db_index=True, null=True)
    in_limits = models.BooleanField(default=True)
    discoverable = models.BooleanField(default=False)
    limits = models.JSONField(default=dict)
    has_subscription = models.BooleanField(default=False)
    backup_repository = models.CharField(max_length=500, default="", blank=True)
    enabled = models.BooleanField(default=True, db_index=True, blank=True)

    objects = SupportStatusManager()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Support status"
        verbose_name_plural = "Support statuses"

    def __str__(self) -> str:
        return f"{self.name}:{self.expiry}"

    def get_verbose(self):
        if self.has_expired_support:
            return gettext("Unpaid subscription")
        return SUPPORT_NAMES.get(self.name, self.name)

    def save_registration(self) -> None:
        if not self.pk:
            SupportStatus.objects.unlink()
        self.save()

    def refresh(
        self, *, site_url: str | None = None, enable_backup: bool = False
    ) -> BackupService | None:
        stats = GlobalStats()
        metrics = MetricsWrapper(None, Metric.SCOPE_GLOBAL, 0)
        data = {
            "secret": self.secret,
            "site_url": site_url
            or get_site_url(reverse("manage").removesuffix("/manage/")),
            "site_title": settings.SITE_TITLE,
            "users": User.objects.count(),
            "projects": Project.objects.count(),
            "components": Component.objects.count(),
            "languages": stats.languages,
            "source_strings": stats.source_strings,
            "strings": stats.all,
            "words": stats.all_words,
            "activity": json.dumps(
                [
                    {
                        "year": year,
                        "month": month,
                        "changes": changes,
                    }
                    for (
                        year,
                        month,
                    ), changes in metrics.monthly_activity_totals.items()
                ]
            ),
        }
        if self.discoverable:
            data["discoverable"] = 1
            data["discovery_verification"] = 1
            data["public_projects"] = json.dumps(
                [
                    {
                        "name": project.name,
                        "url": project.get_absolute_url(),
                        "web": project.web,
                    }
                    for project in Project.objects.filter(
                        access_control__in={
                            Project.ACCESS_PUBLIC,
                            Project.ACCESS_PROTECTED,
                        }
                    ).iterator()
                ]
            )
        ssh_key = ensure_ssh_key()
        if ssh_key:
            data["ssh_key"] = ssh_key["key"]
        response = fetch_url("post", get_support_url(), data=data, timeout=360)
        payload = response.json()
        self.name = payload["name"]
        self.expiry = dateutil.parser.parse(payload["expiry"])
        self.in_limits = payload["in_limits"]
        self.limits = payload["limits"]
        self.has_subscription = payload["has_subscription"]
        self.backup_repository = payload["backup_repository"]
        service = None
        if self.backup_repository:
            if enable_backup:
                validate_backup_path(self.backup_repository)
            service, _ = BackupService.objects.get_or_create(
                repository=self.backup_repository, defaults={"enabled": enable_backup}
            )
        # Invalidate support status cache
        cache.delete(SUPPORT_STATUS_CACHE_KEY)
        return service

    def get_limits_details(self):
        stats = GlobalStats()
        current_values = {
            "hosted_words": stats.all_words,
            "hosted_strings": stats.all,
            "source_strings": stats.source_strings,
            "projects": Project.objects.count(),
            "languages": stats.languages,
        }
        names = {
            "hosted_words": gettext_lazy("Hosted words"),
            "hosted_strings": gettext_lazy("Hosted strings"),
            "source_strings": gettext_lazy("Source strings"),
            "projects": gettext_lazy("Projects"),
            "languages": gettext_lazy("Languages"),
        }
        result = []
        for limit, value in self.limits.items():
            if not value or limit not in names:
                continue
            current = current_values[limit]
            result.append(
                {
                    "name": names[limit],
                    "limit": value,
                    "current": current,
                    "in_limit": current < value,
                }
            )
        return result

    @property
    def has_support(self) -> bool:
        return self.name != "community"

    @property
    def has_expired_support(self) -> bool:
        return self.pk is not None and self.has_subscription and not self.has_support


class BackupService(models.Model):
    repository = models.CharField(
        max_length=500,
        default="",
        verbose_name=gettext_lazy("Backup repository URL"),
        help_text=gettext_lazy(
            "Use /path/to/repo for local backups "
            "or user@host:/path/to/repo "
            "or ssh://user@host:port/path/to/backups for remote SSH backups."
        ),
        validators=[validate_backup_path],
    )
    enabled = models.BooleanField(default=True)
    timestamp = models.DateTimeField(default=timezone.now)
    passphrase = models.CharField(max_length=100, default=make_password)
    paperkey = models.TextField()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Support service"
        verbose_name_plural = "Support services"

    def __str__(self) -> str:
        return self.repository

    @cached_property
    def last_logs(self) -> models.QuerySet[BackupLog]:
        return self.backuplog_set.order_by("-timestamp", "-pk")[:10]

    @cached_property
    def latest_status_logs(self) -> dict[str, BackupLog]:
        events = ("backup", "error", "database", "database-error")
        return {
            log.event: log
            for log in self.backuplog_set.filter(event__in=events)
            .order_by("event", "-timestamp", "-pk")
            .distinct("event")
        }

    @cached_property
    def display_logs(self) -> list[BackupLog]:
        logs = list(self.last_logs)
        for current_log in (self.current_error, self.current_warning):
            if current_log is not None and all(
                log.pk != current_log.pk for log in logs
            ):
                logs.append(current_log)
        return logs

    @cached_property
    def has_repository_logs(self) -> bool:
        return self.backuplog_set.exclude(
            event__in=("database", "database-error")
        ).exists()

    @cached_property
    def has_errors(self) -> bool:
        return self.current_error is not None

    @cached_property
    def has_warnings(self) -> bool:
        return self.current_warning is not None

    @cached_property
    def current_error(self) -> BackupLog | None:
        logs = self.latest_status_logs
        unresolved = []
        for error_event, success_event in (
            ("error", "backup"),
            ("database-error", "database"),
        ):
            if error_event == "database-error" and settings.DATABASE_BACKUP == "none":
                continue
            error = logs.get(error_event)
            success = logs.get(success_event)
            if error is not None and (
                success is None
                or (error.timestamp, error.pk or 0)
                > (success.timestamp, success.pk or 0)
            ):
                unresolved.append(error)
        if not unresolved:
            return None
        return max(unresolved, key=lambda log: (log.timestamp, log.pk or 0))

    @cached_property
    def current_warning(self) -> BackupLog | None:
        if self.current_error is not None:
            return None
        warning_log = (
            self.backuplog_set.filter(warning=True)
            .order_by("-timestamp", "-pk")
            .first()
        )
        if warning_log is None:
            return None
        backup_log = self.latest_status_logs.get("backup")
        if backup_log is None or (warning_log.timestamp, warning_log.pk or 0) >= (
            backup_log.timestamp,
            backup_log.pk or 0,
        ):
            return warning_log
        return None

    def create_backup_log(self, event: str, result: BorgResult) -> None:
        self.backuplog_set.create(
            event=event,
            log=result.output,
            warning=result.has_warnings,
        )

    def ensure_init(self) -> bool:
        if self.paperkey:
            return True

        try:
            self.paperkey = get_paper_key(self.repository)
            self.save(update_fields=["paperkey"])
        except BackupError:
            try:
                result = initialize(self.repository, self.passphrase)
                self.create_backup_log("init", result)
                self.paperkey = get_paper_key(self.repository)
                self.save(update_fields=["paperkey"])
            except BackupError as error:
                self.backuplog_set.create(event="error", log=str(error))
                return False
        return True

    def backup(self) -> None:
        try:
            result = backup(self.repository, self.passphrase)
            self.create_backup_log("backup", result)
        except BackupError as error:
            self.backuplog_set.create(event="error", log=str(error))

    def prune(self) -> None:
        try:
            result = prune(self.repository, self.passphrase)
            self.create_backup_log("prune", result)
        except BackupError as error:
            self.backuplog_set.create(event="error", log=str(error))

    def cleanup(self) -> None:
        initial = self.backuplog_set.filter(event="cleanup").exists()
        try:
            result = cleanup(self.repository, self.passphrase, initial=initial)
            self.create_backup_log("cleanup", result)
        except BackupError as error:
            self.backuplog_set.create(event="error", log=str(error))


class BackupLog(models.Model):
    service = models.ForeignKey(BackupService, on_delete=models.deletion.CASCADE)
    timestamp = models.DateTimeField(default=timezone.now)
    event = models.CharField(
        max_length=100,
        choices=(
            # Translators: Backup repository operation
            ("backup", gettext_lazy("Backup performed")),
            # Translators: Backup repository operation
            ("error", gettext_lazy("Backup failed")),
            # Translators: Backup repository operation
            ("database", gettext_lazy("Database backup performed")),
            # Translators: Backup repository operation
            ("database-error", gettext_lazy("Database backup failed")),
            # Translators: Backup repository operation
            ("prune", gettext_lazy("Deleted the oldest backups")),
            # Translators: Backup repository operation
            ("cleanup", gettext_lazy("Cleaned up backup storage")),
            # Translators: Backup repository operation
            ("init", gettext_lazy("Repository initialization")),
        ),
        db_index=True,
    )
    warning = models.BooleanField(default=False)
    log = models.TextField()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Backup log"
        verbose_name_plural = "Backup logs"

    def __str__(self) -> str:
        return f"{self.service}:{self.event}"


class SupportStatusDict(TypedDict):
    has_support: bool
    in_limits: bool
    has_expired_support: bool
    backup_repository: str
    name: str
    is_hosted_weblate: bool
    is_dedicated: bool


def get_support_status(request: AuthenticatedHttpRequest) -> SupportStatusDict:
    support_status: SupportStatusDict
    if hasattr(request, "weblate_support_status"):
        support_status = request.weblate_support_status
    else:
        support_status = cache.get(SUPPORT_STATUS_CACHE_KEY)
        if support_status is None:
            support_status_instance = SupportStatus.objects.get_current()
            is_hosted = support_status_instance.name == "hosted"
            support_status = {
                "name": support_status_instance.name,
                "is_hosted_weblate": is_hosted
                and settings.SITE_DOMAIN == "hosted.weblate.org",
                "is_dedicated": is_hosted,
                "has_support": support_status_instance.has_support,
                "has_expired_support": support_status_instance.has_expired_support,
                "in_limits": support_status_instance.in_limits,
                "backup_repository": support_status_instance.backup_repository,
            }
            cache.set(SUPPORT_STATUS_CACHE_KEY, support_status, 86400)
        request.weblate_support_status = support_status
    return support_status
