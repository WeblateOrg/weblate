# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import hashlib
import os
import stat
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from base64 import b64decode, b64encode
from contextlib import suppress
from dataclasses import dataclass
from time import time
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.utils import find_command
from django.utils.functional import cached_property
from django.utils.translation import gettext, pgettext_lazy

from weblate.utils import messages
from weblate.utils.commands import get_clean_env
from weblate.utils.data import data_path
from weblate.utils.files import cleanup_error_message, remove_tree
from weblate.utils.hash import calculate_checksum
from weblate.utils.validators import DomainOrIPValidator, resolve_repo_hostname
from weblate.vcs.validation import remaining_validation_timeout

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import AuthenticatedHttpRequest

# SSH key files
KNOWN_HOSTS = "known_hosts"
CONFIG = "config"
STALE_WRAPPER_SECONDS = 30 * 24 * 3600
# Characters with special meaning in a known_hosts host field.
KNOWN_HOSTS_SPECIAL_CHARS = frozenset(" ,*?!|#@[]")
SSH_KEYSCAN_TIMEOUT = 30


class KeyInfo(TypedDict):
    private: str
    public: str
    name: StrOrPromise
    keygen: list[str]


KeyType = Literal["rsa", "ed25519"]


class KeyDetails(TypedDict):
    key: str | None
    fingerprint: NotRequired[str]
    id: NotRequired[str]
    filename: NotRequired[str]
    type: KeyType
    name: StrOrPromise


class HostKeyEntry(TypedDict):
    host: str
    key_type: str
    fingerprint: str
    id: str


@dataclass(frozen=True, slots=True)
class SSHConnection:
    hostname: str
    port: int
    host_key_alias: str | None


KEYS: dict[KeyType, KeyInfo] = {
    "rsa": {
        "private": "id_rsa",
        "public": "id_rsa.pub",
        "name": pgettext_lazy("SSH key type", "RSA"),
        "keygen": ["-b", "4096", "-t", "rsa"],
    },
    "ed25519": {
        "private": "id_ed25519",
        "public": "id_ed25519.pub",
        "name": pgettext_lazy("SSH key type", "Ed25519"),
        "keygen": ["-t", "ed25519"],
    },
}


def ssh_file(filename: str) -> Path:
    """Generate full path to SSH configuration file."""
    return data_path("ssh") / filename


def ensure_ssh_dir() -> Path:
    """Ensure persistent SSH directory exists."""
    path = data_path("ssh")
    path.mkdir(parents=True, exist_ok=True)
    return path


def ssh_wrapper_path(*parts: str) -> Path:
    """Generate full path to cached SSH wrapper files."""
    path = data_path("cache") / "ssh"
    for part in parts:
        path /= part
    return path


def is_known_hosts_name(host: str) -> bool:
    """Accept only one literal hostname for a known_hosts entry."""
    if host.startswith("["):
        name, separator, port = host[1:].rpartition("]:")
        return bool(separator and port.isdecimal() and is_known_hosts_name(name))
    return (
        bool(host) and host.isprintable() and KNOWN_HOSTS_SPECIAL_CHARS.isdisjoint(host)
    )


def is_key_line(key: str) -> bool:
    """Check whether this line looks like a valid known_hosts line."""
    if not key:
        return False
    # Comment
    if key[0] == "#":
        return False
    # Special entry like @cert-authority
    if key[0] == "@":
        return False
    return (
        " ssh-rsa " in key or " ecdsa-sha2-nistp256 " in key or " ssh-ed25519 " in key
    )


def parse_hosts_line(line: str) -> tuple[str, str, str]:
    """Parse single hosts line into tuple host, key fingerprint."""
    host, keytype, key = line.strip().split(None, 3)[:3]
    digest = hashlib.sha256(b64decode(key)).digest()
    fingerprint = b64encode(digest).rstrip(b"=").decode()
    if host.startswith("|1|"):
        # Translators: placeholder SSH hashed hostname
        host = gettext("[hostname hashed]")
    return host, keytype, fingerprint


def get_host_key_entries() -> list[HostKeyEntry]:
    """Return stored host keys with identifiers for management actions."""
    try:
        lines = ssh_file(KNOWN_HOSTS).read_text().splitlines()
    except OSError:
        return []

    result: list[HostKeyEntry] = []
    for line in lines:
        line = line.strip()
        if is_key_line(line):
            host, key_type, fingerprint = parse_hosts_line(line)
            result.append(
                {
                    "host": host,
                    "key_type": key_type,
                    "fingerprint": fingerprint,
                    "id": calculate_checksum(line),
                }
            )
    return result


def get_host_keys() -> list[tuple[str, str, str]]:
    """Return list of host keys."""
    return [
        (entry["host"], entry["key_type"], entry["fingerprint"])
        for entry in get_host_key_entries()
    ]


def get_key_data_raw(
    key_type: KeyType = "rsa", kind: Literal["public", "private"] = "public"
) -> tuple[str, str | None]:
    """Return raw public key data."""
    # Read key data if it exists
    filename = KEYS[key_type][kind]
    key_file = ssh_file(filename)
    if key_file.exists():
        return filename, key_file.read_text()
    return filename, None


def get_key_data(key_type: KeyType = "rsa") -> KeyDetails:
    """Parse host key and returns it."""
    filename, key_data = get_key_data_raw(key_type)
    if key_data is not None:
        _key_type_parsed, key_fingerprint, key_id = key_data.strip().split(None, 2)
        return {
            "key": key_data,
            "fingerprint": key_fingerprint,
            "id": key_id,
            "filename": filename,
            "type": key_type,
            "name": KEYS[key_type]["name"],
        }
    return {
        "key": None,
        "type": key_type,
        "name": KEYS[key_type]["name"],
    }


def get_all_key_data() -> dict[KeyType, KeyDetails]:
    """Return all supported SSH keys."""
    return {key_type: get_key_data(key_type) for key_type in KEYS}


def ensure_ssh_key() -> KeyDetails | None:
    """Ensure SSH key is existing."""
    result = None
    for key_type in KEYS:
        ssh_key = get_key_data(key_type)
        if not ssh_key["key"]:
            generate_ssh_key(None, key_type)
            ssh_key = get_key_data()
        if key_type == "rsa":
            result = ssh_key
    return result


def generate_ssh_key(
    request: AuthenticatedHttpRequest | None, key_type: KeyType = "rsa"
) -> None:
    """Generate SSH key."""
    ensure_ssh_dir()
    key_info = KEYS[key_type]
    keyfile = ssh_file(key_info["private"])
    pubkeyfile = ssh_file(key_info["public"])
    try:
        # Actually generate the key
        subprocess.run(
            # ruff: ignore[start-process-with-partial-path]
            [
                "ssh-keygen",
                "-q",
                *key_info["keygen"],
                "-N",
                "",
                "-C",
                settings.SITE_TITLE,
                "-f",
                keyfile,
            ],
            text=True,
            check=True,
            capture_output=True,
            env=get_clean_env(),
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        error = getattr(exc, "output", "").strip()
        if not error:
            error = str(exc)
        messages.error(
            request,
            gettext("Could not generate key: %s") % cleanup_error_message(error),
        )
        return

    # Fix key permissions
    os.chmod(keyfile, stat.S_IWUSR | stat.S_IRUSR)
    os.chmod(pubkeyfile, stat.S_IWUSR | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    messages.success(request, gettext("Created new SSH key."))


def extract_url_host_port(repo: str) -> tuple[str | None, int | None]:
    """Extract hostname and port from repository URL."""
    try:
        parsed = urlparse(repo)
        if not parsed.hostname:
            parsed = urlparse(f"ssh://{repo}")
    except ValueError:
        # Could not parse URL
        return None, None
    if not parsed.hostname:
        # Could not parse URL
        return None, None
    validator = DomainOrIPValidator()
    try:
        validator(parsed.hostname)
    except ValidationError:
        # Not a valid hostname
        return None, None
    port: int | None
    try:
        port = parsed.port
    except ValueError:
        port = None
    return parsed.hostname, port


def add_host_key_error(
    request: AuthenticatedHttpRequest | None, error_text: str
) -> None:
    error_text = cleanup_error_message(error_text.strip())
    if error_text:
        messages.error(
            request, gettext("Could not fetch public key for a host: %s") % error_text
        )
    else:
        messages.error(request, gettext("Could not fetch public key for a host."))


def store_host_key_scan_result(
    request: AuthenticatedHttpRequest | None,
    result: subprocess.CompletedProcess[str],
    accept_fingerprint: str | None,
) -> None:
    keys = set()
    was_key = False
    for key in result.stdout.splitlines():
        key = key.strip()
        if not is_key_line(key):
            continue
        was_key = True
        host, keytype, fingerprint = parse_hosts_line(key)
        if accept_fingerprint:
            if fingerprint == accept_fingerprint:
                messages.success(
                    request,
                    gettext(
                        "Added host key for %(host)s with fingerprint %(fingerprint)s (%(keytype)s)."
                    )
                    % {
                        "host": host,
                        "fingerprint": fingerprint,
                        "keytype": keytype,
                    },
                )
                keys.add(key)
            else:
                messages.warning(
                    request,
                    gettext(
                        "Skipped host key for %(host)s with fingerprint %(fingerprint)s (%(keytype)s)."
                    )
                    % {
                        "host": host,
                        "fingerprint": fingerprint,
                        "keytype": keytype,
                    },
                )
        else:
            messages.warning(
                request,
                gettext(
                    "Added host key for %(host)s with fingerprint %(fingerprint)s (%(keytype)s), please verify that it is correct."
                )
                % {
                    "host": host,
                    "fingerprint": fingerprint,
                    "keytype": keytype,
                },
            )
            keys.add(key)
    if keys:
        known_hosts_file = ssh_file(KNOWN_HOSTS)
        ensure_ssh_dir()
        # Remove existing key entries
        if known_hosts_file.exists():
            with known_hosts_file.open() as handle:
                keys.difference_update(line.strip() for line in handle)
        # Write any new keys
        if keys:
            with known_hosts_file.open(mode="a") as handle:
                for key in keys:
                    handle.write(key)
                    handle.write("\n")
    elif not was_key:
        add_host_key_error(request, result.stderr or result.stdout)


def add_host_key(
    request: AuthenticatedHttpRequest | None,
    host: str,
    port: int | None = None,
    *,
    accept_fingerprint: str | None = None,
    host_key_alias: str | None = None,
    restrict_private: bool = False,
    validated_addresses: tuple[str, ...] | None = None,
) -> None:
    """Add host key for a host."""
    if not is_known_hosts_name(host) or (
        host_key_alias is not None and not is_known_hosts_name(host_key_alias)
    ):
        messages.error(request, gettext("Invalid host name given!"))
    else:
        resolved_hosts: tuple[str, ...] = ()
        if validated_addresses is not None:
            resolved_hosts = validated_addresses
        elif restrict_private:
            try:
                resolved_hosts = resolve_repo_hostname(host)
            except ValidationError as error:
                add_host_key_error(request, "; ".join(error.messages))
                return
        if validated_addresses is not None and not resolved_hosts:
            add_host_key_error(
                request, gettext("No validated SSH addresses available.")
            )
            return
        cmdline = ["ssh-keyscan"]
        if port:
            cmdline.extend(["-p", str(port)])
        if not resolved_hosts:
            resolved_hosts = (host,)
        cmdline.extend(["--", *resolved_hosts])
        timeout = remaining_validation_timeout(SSH_KEYSCAN_TIMEOUT)
        if timeout <= 0:
            add_host_key_error(request, gettext("SSH host key scan timed out."))
            return
        try:
            result = subprocess.run(
                cmdline,
                env=get_clean_env(),
                check=True,
                text=True,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            add_host_key_error(request, gettext("SSH host key scan timed out."))
            return
        except subprocess.CalledProcessError as exc:
            add_host_key_error(request, exc.stderr or exc.stdout)
            return
        except OSError as exc:
            add_host_key_error(request, str(exc))
            return

        known_host = get_known_host_name(host, port, host_key_alias)
        output_lines = []
        for line in result.stdout.splitlines():
            if line.startswith("#"):
                output_lines.append(line)
                continue
            _scanned_host, separator, key = line.partition(" ")
            output_lines.append(f"{known_host}{separator}{key}" if separator else line)
        result.stdout = "\n".join(output_lines)
        try:
            store_host_key_scan_result(request, result, accept_fingerprint)
        except OSError as exc:
            add_host_key_error(request, str(exc))


def get_known_host_name(
    host: str, port: int | None, host_key_alias: str | None = None
) -> str:
    """Return the name OpenSSH uses for a host key lookup."""
    return host_key_alias or (f"[{host}]:{port}" if port and port != 22 else host)


def has_host_key(
    host: str, port: int | None, host_key_alias: str | None = None
) -> bool:
    """Fail closed when determining whether a host already has a trusted key."""
    known_hosts = ssh_file(KNOWN_HOSTS)
    if not known_hosts.exists():
        return False
    keygen = find_command("ssh-keygen")
    if keygen is None:
        return True
    try:
        result = subprocess.run(
            [
                keygen,
                "-F",
                get_known_host_name(host, port, host_key_alias),
                "-f",
                known_hosts.as_posix(),
            ],
            env=get_clean_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return result.returncode != 1


def remove_host_key(request: AuthenticatedHttpRequest | None, host_key_id: str) -> bool:
    """Remove stored host key by its stable identifier."""
    known_hosts_file = ssh_file(KNOWN_HOSTS)
    try:
        with known_hosts_file.open() as handle:
            lines = handle.readlines()
    except OSError:
        messages.error(request, gettext("Could not read stored host keys."))
        return False

    removed_keys: list[tuple[str, str, str]] = []
    remaining_lines = []
    for line in lines:
        stripped = line.strip()
        if is_key_line(stripped) and calculate_checksum(stripped) == host_key_id:
            removed_keys.append(parse_hosts_line(stripped))
            continue
        remaining_lines.append(line)

    if not removed_keys:
        messages.error(request, gettext("Could not find the selected host key."))
        return False

    try:
        with known_hosts_file.open(mode="w") as handle:
            handle.writelines(remaining_lines)
    except OSError:
        messages.error(request, gettext("Could not update stored host keys."))
        return False

    for host, key_type, fingerprint in removed_keys:
        messages.success(
            request,
            gettext(
                "Removed host key for %(host)s with fingerprint %(fingerprint)s (%(keytype)s)."
            )
            % {
                "host": host,
                "fingerprint": fingerprint,
                "keytype": key_type,
            },
        )

    return True


GITHUB_RSA_KEY = (
    "AAAAB3NzaC1yc2EAAAABIwAAAQEAq2A7hRGmdnm9tUDbO9IDSwBK6TbQa+PXYPCPy6rbTrTtw7"
    "PHkccKrpp0yVhp5HdEIcKr6pLlVDBfOLX9QUsyCOV0wzfjIJNlGEYsdlLJizHhbn2mUjvSAHQq"
    "ZETYP81eFzLQNnPHt4EVVUh7VfDESU84KezmD5QlWpXLmvU31/yMf+Se8xhHTvKSCZIFImWwoG"
    "6mbUoWf9nzpIoaSjB+weqqUUmpaaasXVal72J+UX2B+2RPW3RcT0eOzQgqlJL3RKrTJvdsjE3J"
    "EAvGq3lGHSZXy28G3skua2SmVi/w4yCE6gbODqnTWlg7+wC604ydGXA8VJiS5ap43JXiUFFAaQ=="
)


def cleanup_host_keys(
    # ruff: ignore[any-type]
    *args: Any,
    logger: Callable[[str], Any] = print,
    # ruff: ignore[any-type]
    **kwargs: Any,
) -> None:
    known_hosts_file = ssh_file(KNOWN_HOSTS)
    if not known_hosts_file.exists():
        return
    keys = []
    with known_hosts_file.open() as handle:
        for line in handle:
            # Ignore IP address based RSA keys for GitHub, these
            # are duplicate to hostname based and cause problems on
            # migration to ECDSA.
            # See https://github.com/WeblateOrg/weblate/issues/6830
            if line[0].isdigit() and GITHUB_RSA_KEY in line:
                logger(f"Removing deprecated RSA key for GitHub: {line.strip()}")
                continue

            # Avoid duplicates
            if line in keys:
                logger(f"Skipping duplicate key: {line.strip()}")
                continue

            keys.append(line)

    with known_hosts_file.open(mode="w") as handle:
        handle.writelines(keys)


def remove_wrapper_path(path: Path) -> None:
    """Remove generated SSH wrapper path."""
    if path.is_dir() and not path.is_symlink():
        remove_tree(path, ignore_errors=True)
    else:
        with suppress(OSError):
            path.unlink()


def get_wrapper_access_time(path: Path) -> float | None:
    """Return latest access time for a generated wrapper path."""
    candidates = [path]
    if path.is_dir():
        children = list(path.iterdir())
        if children:
            candidates = children

    access_time: float | None = None
    for candidate in candidates:
        with suppress(OSError):
            candidate_atime = candidate.stat().st_atime
            if access_time is None or candidate_atime > access_time:
                access_time = candidate_atime
    return access_time


def cleanup_legacy_wrapper_dirs(
    # ruff: ignore[any-type]
    *args: Any,
    logger: Callable[[str], Any] = print,
    # ruff: ignore[any-type]
    **kwargs: Any,
) -> None:
    legacy_dir = data_path("ssh")
    if not legacy_dir.exists():
        return

    for path in legacy_dir.glob("bin-*"):
        logger(f"Removing obsolete SSH wrapper: {path}")
        remove_wrapper_path(path)


def cleanup_stale_wrapper_dirs(
    # ruff: ignore[any-type]
    *args: Any,
    stale_seconds: int = STALE_WRAPPER_SECONDS,
    logger: Callable[[str], Any] = print,
    # ruff: ignore[any-type]
    **kwargs: Any,
) -> None:
    cache_dir = ssh_wrapper_path()
    if not cache_dir.exists():
        return

    cutoff = time() - stale_seconds
    current_wrapper = SSHWrapper().path
    for path in cache_dir.glob("bin-*"):
        if path == current_wrapper:
            continue
        access_time = get_wrapper_access_time(path)
        if access_time is None or access_time >= cutoff:
            continue
        logger(f"Removing stale SSH wrapper from cache: {path}")
        remove_wrapper_path(path)


def can_generate_key() -> bool:
    """Check whether we can generate key."""
    return find_command("ssh-keygen") is not None


def resolve_ssh_destination(
    hostname: str,
    username: str | None,
    explicit_port: int | None,
) -> tuple[str, int]:
    """Resolve the effective OpenSSH destination without connecting."""
    connection = resolve_ssh_connection(hostname, username, explicit_port)
    return connection.hostname, connection.port


def resolve_ssh_connection(
    hostname: str,
    username: str | None,
    explicit_port: int | None,
) -> SSHConnection:
    """Read the effective OpenSSH destination and host key alias."""
    destination = f"{username}@{hostname}" if username else hostname
    command = [SSH_WRAPPER.filename.as_posix(), "-G"]
    if explicit_port is not None:
        command.extend(("-p", str(explicit_port)))
    command.extend(("--", destination))

    timeout = remaining_validation_timeout(30)
    if timeout <= 0:
        raise ValidationError(
            gettext("Could not determine the effective SSH destination in time."),
            code="ssh_destination_unresolved",
        )
    try:
        SSH_WRAPPER.create()
        result = subprocess.run(
            command,
            env=get_clean_env(),
            check=True,
            text=True,
            capture_output=True,
            timeout=remaining_validation_timeout(30),
        )
    except subprocess.TimeoutExpired as error:
        raise ValidationError(
            gettext("Could not determine the effective SSH destination in time."),
            code="ssh_destination_unresolved",
        ) from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()
        if not detail:
            raise ValidationError(
                gettext("Could not determine the effective SSH destination."),
                code="ssh_destination_unresolved",
            ) from error
        detail = cleanup_error_message(detail)
        raise ValidationError(
            gettext("Could not determine the effective SSH destination: %s") % detail,
            code="ssh_destination_unresolved_with_error",
            params={"error": detail},
        ) from error
    except OSError as error:
        detail = cleanup_error_message(str(error))
        raise ValidationError(
            gettext("Could not determine the effective SSH destination: %s") % detail,
            code="ssh_destination_unresolved_with_error",
            params={"error": detail},
        ) from error

    configuration: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition(" ")
        if separator:
            configuration[key.casefold()] = value.strip()

    effective_hostname = configuration.get("hostname")
    effective_port = configuration.get("port")
    if not effective_hostname or not effective_port:
        raise ValidationError(
            gettext("Could not determine the effective SSH destination."),
            code="ssh_destination_unresolved",
        )
    try:
        parsed_port = int(effective_port)
    except ValueError as error:
        raise ValidationError(
            gettext("Could not determine the effective SSH destination."),
            code="ssh_destination_unresolved",
        ) from error
    if not 0 < parsed_port <= 65535:
        raise ValidationError(
            gettext("Could not determine the effective SSH destination."),
            code="ssh_destination_unresolved",
        )
    return SSHConnection(
        effective_hostname, parsed_port, configuration.get("hostkeyalias")
    )


SSH_WRAPPER_TEMPLATE = r"""#!/bin/sh
exec {command} \
    -o "UserKnownHostsFile={known_hosts}" \
    -o "IdentityFile={identity_rsa}" \
    -o "IdentityFile={identity_ed25519}" \
    -o StrictHostKeyChecking=yes \
    -o HashKnownHosts=no \
    -o UpdateHostKeys=yes \
    -o ConnectTimeout=20 \
    -o BatchMode=yes \
    -o IgnoreUnknown=WarnWeakCrypto \
    -o WarnWeakCrypto=no-pq-kex \
    -F {config_file} \
    {extra_args} \
    "$@"
"""


class SSHWrapper:
    # Custom ssh wrapper
    # - use custom location for known hosts and key
    # - do not hash it
    # - strict hosk key checking
    # - force not using system configuration (to avoid evil things as SendEnv)
    # - suppress the OpenSSH 10.1 post-quantum warning without changing KEX
    # - ignore WarnWeakCrypto on older clients

    @cached_property
    def digest(self) -> str:
        return calculate_checksum(self.get_content())

    @property
    def path(self) -> Path:
        """
        Calculates unique wrapper path.

        It is based on the wrapper content and stored in cache.
        """
        return ssh_wrapper_path(f"bin-{self.digest}")

    def get_content(self, command: str = "ssh") -> str:
        return SSH_WRAPPER_TEMPLATE.format(
            command=command,
            known_hosts=ssh_file(KNOWN_HOSTS).as_posix(),
            config_file=ssh_file(CONFIG).as_posix(),
            identity_rsa=ssh_file(KEYS["rsa"]["private"]).as_posix(),
            identity_ed25519=ssh_file(KEYS["ed25519"]["private"]).as_posix(),
            extra_args=settings.SSH_EXTRA_ARGS,
        )

    @property
    def filename(self) -> Path:
        """Calculate unique wrapper filename."""
        return self.path / "ssh"

    def create(self) -> None:
        """Create wrapper for SSH to pass custom known hosts and key."""
        self.path.mkdir(parents=True, exist_ok=True)
        ensure_ssh_dir()

        ssh_config = ssh_file(CONFIG)
        if not ssh_config.exists():
            with suppress(OSError), ssh_config.open(mode="x") as handle:
                handle.write(
                    "# SSH configuration for customising SSH client in Weblate\n"
                )

        for command in ("ssh", "scp"):
            path = find_command(command)
            if path is None:
                continue
            filename = self.path / command
            content = self.get_content(path).encode("utf-8")

            if (
                filename.is_symlink()
                or not filename.is_file()
                or filename.read_bytes() != content
            ):
                with tempfile.NamedTemporaryFile(
                    dir=self.path,
                ) as handle:
                    handle.write(content)
                    handle.flush()
                    os.chmod(
                        handle.name,
                        0o755,  # ruff: ignore[bad-file-permissions]
                    )
                    os.replace(handle.name, filename)

            if not os.access(filename, os.X_OK):
                filename.chmod(0o755)


SSH_WRAPPER = SSHWrapper()
