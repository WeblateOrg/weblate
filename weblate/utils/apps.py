# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import errno
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import time
from contextlib import suppress
from datetime import timedelta
from email.utils import parseaddr
from itertools import chain
from pathlib import Path
from shutil import disk_usage
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

import httpx2
from celery.exceptions import TimeoutError as CeleryTimeoutError
from django.apps import AppConfig
from django.conf import settings
from django.core.cache import cache
from django.core.checks import Error, Info, register
from django.core.checks import Warning as DjangoWarning
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import get_connection
from django.core.mail.backends.smtp import EmailBackend as SMTPEmailBackend
from django.db import DatabaseError, connections
from django.db.models import CharField, TextField
from django.db.models.functions import MD5, Lower
from django.utils import timezone
from django.utils.translation import gettext
from packaging.version import Version

from weblate.utils.html import format_html_join_comma, list_to_tuples

from .celery import is_celery_queue_long
from .checks import weblate_check
from .classloader import ClassLoader
from .const import HEARTBEAT_FREQUENCY
from .data import data_path
from .db import (
    PostgreSQLRegexLookup,
    PostgreSQLSearchLookup,
    PostgreSQLSubstringLookup,
    get_database_size,
    get_invalid_database_statistics,
    measure_database_latency,
)
from .docker import DOCKER_WARNING_MAX_DISPLAY_SOURCES, get_docker_startup_warnings
from .encoding import get_filesystem_encoding, get_locale_encoding, get_python_encoding
from .errors import init_error_collection
from .filesystem import (
    FILESYSTEM_LATENCY_WARNING,
    get_filesystem_latencies,
    get_filesystem_latency_paths,
)
from .site import check_domain, get_site_domain
from .version import VERSION_BASE, get_latest_version

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from celery.result import AsyncResult
    from django.core.checks import CheckMessage
    from django.db.models.lookups import Lookup


GOOD_CACHE = {"MemcachedCache", "PyLibMCCache", "DatabaseCache", "RedisCache"}
DEFAULT_MAILS = {
    "root@localhost",
    "webmaster@localhost",
    "noreply@example.com",
    "weblate@example.com",
}
DEFAULT_SECRET_KEYS = {
    "jm8fqjlg+5!#xu%e-oh#7!$aa7!6avf7ud*_v=chdrb9qdco6(",
    "secret key used for tests only",
}
CACHE_EXEC_CHECK_PREFIX = ".weblate-cache-exec-"


def run_cache_exec_probe(cache_dir: Path) -> subprocess.CompletedProcess[bytes]:
    with TemporaryDirectory(dir=cache_dir, prefix=CACHE_EXEC_CHECK_PREFIX) as tempdir:
        probe = Path(tempdir) / "probe"
        probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        probe.chmod(0o755)
        return subprocess.run(
            [probe.as_posix()],
            check=False,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=5,
        )


def check_cache_dir_executable(cache_dir: Path) -> CheckMessage | None:
    """Check whether Weblate can execute generated files from cache."""
    message = (
        "Cannot execute files from {}, check your CACHE_DIR settings and mount options."
    )
    try:
        result = run_cache_exec_probe(cache_dir)
        if result.returncode:
            status = result.returncode
            return weblate_check(
                "weblate.C044",
                f"{message.format(cache_dir)} The check exited with status {status}.",
            )
    except (OSError, subprocess.SubprocessError) as error:
        return weblate_check("weblate.C044", f"{message.format(cache_dir)} {error}")

    return None


@register(deploy=True)
def check_mail_connection(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    errors: list[CheckMessage] = []
    try:
        connection = get_connection(timeout=5)
        connection.open()
        connection.close()
    except Exception as error:
        message = "Cannot send e-mail ({}), please check EMAIL_* settings."
        errors.append(weblate_check("weblate.E003", message.format(error)))

    return errors


def check_celery_response(
    errors: list[CheckMessage],
    result: AsyncResult,
    start: float,
    ping_task: Callable[[], Mapping[str, object]],
) -> None:
    pong = result.get(timeout=10, disable_sync_subtasks=False)
    cache.set("celery_latency", round(1000 * (time.monotonic() - start)))
    current = ping_task()
    # Check for outdated Celery running different version of configuration
    if current != pong:
        if pong is None:
            # Celery runs Weblate 4.0 or older
            differing = ["version"]
        else:
            differing = [
                key
                for key, value in current.items()
                if key not in pong or value != pong[key]
            ]
        errors.append(
            weblate_check(
                "weblate.E034",
                f"The Celery process is outdated or misconfigured. Following items differ: {format_html_join_comma('{}', list_to_tuples(differing))}",
            )
        )


@register(deploy=True)
def check_celery(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    # Import this lazily to avoid evaluating settings too early
    from weblate.utils.tasks import ping  # ruff: ignore[import-outside-top-level]

    errors: list[CheckMessage] = []
    if settings.CELERY_TASK_ALWAYS_EAGER:
        errors.append(
            weblate_check(
                "weblate.E005", "Celery is configured in the eager mode", Error
            )
        )
    elif settings.CELERY_BROKER_URL == "memory://":
        errors.append(
            weblate_check(
                "weblate.E026", "Celery is configured to store queue in local memory"
            )
        )
    else:
        if is_celery_queue_long():
            errors.append(
                weblate_check(
                    "weblate.E009",
                    "The Celery tasks queue is too long, either the worker "
                    "is not running, or is too slow.",
                )
            )

        start = time.monotonic()
        result = ping.delay()
        try:
            check_celery_response(errors, result, start, ping)
        except CeleryTimeoutError:
            errors.append(
                weblate_check(
                    "weblate.E019",
                    "The Celery does not process tasks, or is too slow "
                    "in processing them.",
                )
            )
        except NotImplementedError:
            errors.append(
                weblate_check(
                    "weblate.E020",
                    "The Celery is not configured to store results, "
                    "CELERY_RESULT_BACKEND is probably not set.",
                )
            )

    heartbeat = cache.get("celery_heartbeat")
    loaded = cache.get("celery_loaded")
    now = time.time()
    if (
        loaded
        and now - loaded > HEARTBEAT_FREQUENCY
        and (not heartbeat or now - heartbeat > HEARTBEAT_FREQUENCY * 10)
    ):
        errors.append(
            weblate_check(
                "weblate.C030",
                "The Celery beat scheduler is not executing periodic tasks "
                "in a timely manner.",
            )
        )

    return errors


def check_database_statistics(errors: list[CheckMessage]) -> None:
    invalid_statistics = get_invalid_database_statistics()
    if not invalid_statistics:
        return

    displayed = invalid_statistics[:10]
    relations = ", ".join(displayed)
    if remaining := len(invalid_statistics) - len(displayed):
        relations = f"{relations}, and {remaining} more"
    errors.append(
        weblate_check(
            "weblate.C047",
            "PostgreSQL relation statistics are corrupted for "
            f"{relations}. Run ANALYZE on the affected relations.",
        )
    )


@register(deploy=True)
def check_database(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    errors: list[CheckMessage] = []
    connection = connections["default"]
    if connection.vendor != "postgresql":
        errors.append(
            weblate_check(
                "weblate.E006",
                "Weblate now requires PostgreSQL. Support for other databases has been removed.",
                Error,
            )
        )

    try:
        if connection.vendor == "postgresql" and connection.get_database_version() < (
            15,
        ):
            return [
                weblate_check(
                    "weblate.E051",
                    "Weblate requires PostgreSQL 15 or later. Upgrade the database server before upgrading Weblate.",
                    Error,
                )
            ]

        delta = measure_database_latency()
        if delta > 120:
            errors.append(
                weblate_check(
                    "weblate.C038",
                    f"The database seems slow, the query took {delta} milliseconds",
                )
            )

        check_database_statistics(errors)

    except DatabaseError as error:
        errors.append(
            weblate_check(
                "weblate.C037",
                f"Could not connect to the database: {error}",
            )
        )

    return errors


@register(deploy=True)
def check_cache(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check for sane caching."""
    errors: list[CheckMessage] = []

    cache_backend = cast("str", settings.CACHES["default"]["BACKEND"]).split(".")[-1]
    if cache_backend not in GOOD_CACHE:
        errors.append(
            weblate_check(
                "weblate.E007",
                "The configured cache backend will lead to serious "
                "performance or consistency issues.",
            )
        )

    if settings.ENABLE_AVATARS and "avatar" not in settings.CACHES:
        errors.append(
            weblate_check(
                "weblate.E008",
                "Please set up separate avatar caching to reduce pressure "
                "on the default cache.",
                Error,
            )
        )

    return errors


@register(deploy=True)
def check_settings(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check for sane settings."""
    errors: list[CheckMessage] = []

    def is_default_admin_email(admin: str | tuple[str, str]) -> bool:
        if isinstance(admin, tuple):
            admin_mail = admin[1]
        else:
            admin_mail = parseaddr(admin)[1] or admin

        return any(email in admin_mail for email in DEFAULT_MAILS)

    if not settings.ADMINS or any(
        is_default_admin_email(admin) for admin in settings.ADMINS
    ):
        errors.append(
            weblate_check(
                "weblate.E011",
                "E-mail addresses for site admins are misconfigured",
                Error,
            )
        )

    if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend":
        # Address validation does not require a connection or working TLS settings.
        smtp_backend = SMTPEmailBackend(use_tls=False, use_ssl=False)
        for index, admin in enumerate(settings.ADMINS, start=1):
            # Django uses only the address from legacy (name, address) pairs.
            admin_mail = admin[1] if isinstance(admin, tuple) else admin
            try:
                smtp_backend.prep_address(admin_mail)
            except ValueError:
                errors.append(
                    weblate_check(
                        "weblate.E011",
                        gettext(
                            "ADMINS entry %(index)d is not a valid SMTP recipient. "
                            "Use a plain e-mail address or quote the display name."
                        )
                        % {"index": index},
                        Error,
                    )
                )

    if settings.EMAIL_BACKEND != "django.core.mail.backends.dummy.EmailBackend":
        if settings.SERVER_EMAIL in DEFAULT_MAILS:
            errors.append(
                weblate_check(
                    "weblate.E012",
                    "The server e-mail address should be changed from its default value",
                )
            )
        if settings.DEFAULT_FROM_EMAIL in DEFAULT_MAILS:
            errors.append(
                weblate_check(
                    "weblate.E013",
                    'The "From" e-mail address should be changed from its default value',
                )
            )

    if settings.SECRET_KEY in DEFAULT_SECRET_KEYS:
        errors.append(
            weblate_check(
                "weblate.E014",
                "The cookie secret key should be changed from its default value",
            )
        )

    if not settings.ALLOWED_HOSTS:
        errors.append(weblate_check("weblate.E015", "No allowed hosts are set up"))
    return errors


@register(deploy=True)
def check_class_loader(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    errors: list[CheckMessage] = []
    for instance in ClassLoader.instances:
        try:
            instance.load_data()
        except ImproperlyConfigured as error:
            errors.append(weblate_check("weblate.E028", str(error)))
    return errors


@register
def check_data_writable(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check we can write to data dir."""
    errors: list[CheckMessage] = []
    if not settings.DATA_DIR:
        return [
            weblate_check(
                "weblate.E002",
                "DATA_DIR is not configured.",
            )
        ]
    dirs: list[Path] = [
        Path(settings.DATA_DIR),
        data_path("home"),
        data_path("ssh"),
        data_path("vcs"),
        data_path("backups"),
        data_path("fonts"),
        data_path("cache") / "ssh",
        data_path("cache") / "fonts",
        data_path("cache") / "matplotlib",
    ]
    message = "Path {} is not writable, check your DATA_DIR and CACHE_DIR settings."
    cache_path = data_path("cache") / "ssh"
    for path in dirs:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            errors.append(weblate_check("weblate.E002", message.format(path), Error))
            continue
        if not os.access(path, os.W_OK):
            errors.append(weblate_check("weblate.E002", message.format(path), Error))

    if os.access(cache_path, os.W_OK) and (
        executable_error := check_cache_dir_executable(cache_path)
    ):
        errors.append(executable_error)

    return errors


@register
def check_site(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    errors: list[CheckMessage] = []
    if not check_domain(get_site_domain()):
        errors.append(weblate_check("weblate.E017", "Correct the site domain"))
    return errors


@register(deploy=True)
def check_perms(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check that the data dir can be written to."""
    if not settings.DATA_DIR:
        return []
    start = time.monotonic()
    errors: list[CheckMessage] = []
    uid = os.getuid()
    message = "The path {} is owned by a different user, check your DATA_DIR settings."
    for dirpath, dirnames, filenames in os.walk(settings.DATA_DIR):
        for name in chain(dirnames, filenames):
            # Skip toplevel lost+found dir, that one is typically owned by root
            # on filesystem toplevel directory. Also skip settings-override.py
            # used in the Docker container as that one is typically bind mounted
            # with different permissions (and Weblate is not expected to write
            # to it).
            if dirpath == settings.DATA_DIR and name in {
                "lost+found",
                "settings-override.py",
            }:
                continue
            path = os.path.join(dirpath, name)
            try:
                stat = os.lstat(path)
            except OSError as error:
                # File was removed meanwhile
                if error.errno == errno.ENOENT:
                    continue
                raise
            if stat.st_uid != uid:
                errors.append(weblate_check("weblate.E027", message.format(path)))
        if time.monotonic() - start > 15:
            break

    return errors


@register(deploy=True)
def check_errors(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check that error collection is configured."""
    if (
        hasattr(settings, "ROLLBAR")
        or settings.SENTRY_DSN
        or settings.GOOGLE_CLOUD_ERROR_REPORTING is not None
    ):
        return []
    return [
        weblate_check(
            "weblate.I021",
            "Error collection is not set up, "
            "it is highly recommended for production use",
            Info,
        )
    ]


@register
def check_encoding(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check that the encoding is UTF-8."""
    if (
        get_filesystem_encoding() == "utf-8"
        and get_python_encoding() == "utf-8"
        and get_locale_encoding() == "utf-8"
    ):
        return []
    return [
        weblate_check(
            "weblate.C023",
            "System encoding is not UTF-8, processing non-ASCII strings will break",
        )
    ]


@register(deploy=True)
def check_database_size(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check that PostgreSQL database size can be collected."""
    connection = connections["default"]
    if connection.vendor != "postgresql":
        return []

    database_size = get_database_size()
    if database_size is None:
        return [
            weblate_check(
                "weblate.C045",
                "Could not determine PostgreSQL database disk usage",
            )
        ]

    return []


@register(deploy=True)
def check_diskspace(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check free disk space."""
    if settings.DATA_DIR:
        try:
            usage = disk_usage(settings.DATA_DIR)
        except OSError:
            # check_data_writable will trigger for this
            return []
        if usage is None:
            return []
        # Show critical error on really low space, error on low space
        if usage.free < 20_000_000:
            message = f"There is not enough free space in {settings.DATA_DIR}"
            return [weblate_check("weblate.C032", message)]
        if usage.free < 100_000_000:
            message = f"The disk space in {settings.DATA_DIR} is running low"
            return [weblate_check("weblate.E043", message, Error)]
    return []


@register(deploy=True)
def check_filesystem_latency(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Check filesystem metadata lookup latency."""
    errors: list[CheckMessage] = []
    paths = get_filesystem_latency_paths()
    for name, latency in get_filesystem_latencies().items():
        if latency is None or latency <= FILESYSTEM_LATENCY_WARNING:
            continue
        errors.append(
            weblate_check(
                "weblate.W048",
                f"The filesystem at {paths[name]} seems slow; metadata lookups "
                f"took {latency:g} milliseconds (configured by {name}).",
                DjangoWarning,
            )
        )
    return errors


@register(deploy=True)
def check_uwsgi_python_executable(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Detect uWSGI using its own executable to launch Python helpers."""
    if not sys.executable:
        return []

    executable = Path(sys.executable)
    names = {executable.name}
    with suppress(OSError, RuntimeError):
        names.add(executable.resolve(strict=True).name)
    if not any(name.startswith("uwsgi") for name in names):
        return []

    return [
        weblate_check(
            "weblate.W055",
            gettext(
                "uWSGI is configured to launch Weblate's Python helpers with "
                "the uWSGI executable. Set py-executable to the absolute path "
                "to your virtual environment's bin/python and restart uWSGI."
            ),
            DjangoWarning,
        )
    ]


@register(deploy=True)
def check_docker_startup_warnings(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    """Report actionable warnings emitted during Docker container startup."""
    errors: list[CheckMessage] = []
    for warning, sources in get_docker_startup_warnings().items():
        displayed_sources = sources[:DOCKER_WARNING_MAX_DISPLAY_SOURCES]
        omitted_sources = len(sources) - len(displayed_sources)
        source = ", ".join(displayed_sources)
        if omitted_sources:
            source = f"{source}, and {omitted_sources} more"
        errors.append(
            weblate_check(
                "weblate.W049",
                f"Docker startup warning from {source}: {warning}",
                DjangoWarning,
            )
        )
    return errors


@register(deploy=True)
def check_version(
    *,
    app_configs: Sequence[AppConfig] | None,
    databases: Sequence[str] | None,
    **kwargs: object,
) -> Iterable[CheckMessage]:
    try:
        latest = get_latest_version()
    except (ValueError, OSError, httpx2.HTTPError):
        return []
    if Version(latest.version) > Version(VERSION_BASE):
        # With release every two months, this gets triggered after three releases
        if latest.timestamp + timedelta(days=180) < timezone.now():
            return [
                weblate_check(
                    "weblate.C031",
                    f"Your Weblate version is outdated, please upgrade to {latest.version}.",
                )
            ]
        return [
            weblate_check(
                "weblate.I031",
                f"New Weblate version is available, please upgrade to {latest.version}.",
                Info,
            )
        ]
    return []


class UtilsConfig(AppConfig):
    name = "weblate.utils"
    label = "utils"
    verbose_name = "Utils"

    def ready(self) -> None:
        super().ready()
        init_error_collection()

        lookups: list[tuple[type[Lookup]] | tuple[type[Lookup], str]] = [
            (PostgreSQLSearchLookup,),
            (PostgreSQLSubstringLookup,),
            (PostgreSQLRegexLookup, "trgm_regex"),
            (cast("type[Lookup]", MD5),),
            (cast("type[Lookup]", Lower),),
        ]

        for lookup in lookups:
            CharField.register_lookup(*lookup)
            TextField.register_lookup(*lookup)
