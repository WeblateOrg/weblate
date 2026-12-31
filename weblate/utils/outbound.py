# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import ipaddress
import json
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from asyncio import get_running_loop
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from urllib.request import getproxies_environment

from django.core.exceptions import ValidationError
from django.http.request import validate_host
from django.utils.translation import gettext
from idna import IDNAError
from idna import encode as idna_encode

from weblate.utils.errors import add_breadcrumb

if TYPE_CHECKING:
    from collections.abc import Iterable

LOCAL_HOST_SUFFIXES = (
    ".local",
    ".localhost",
)

# IPv6 transition prefixes whose addresses encode an IPv4 destination.  On
# hosts where NAT64 translation is configured, the kernel routes packets sent
# to these addresses to the embedded IPv4 endpoint, so they must be unwrapped
# before consulting ipaddress.is_global - which classifies 64:ff9b::/96 as
# globally routable.
_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE_PREFIX = ipaddress.IPv6Network("64:ff9b:1::/48")
_SIXTOFOUR_PREFIX = ipaddress.IPv6Network("2002::/16")
_IPV4_COMPAT = ipaddress.IPv6Network("::0.0.0.0/96")
_NON_PUBLIC_SPECIAL_USE_PREFIXES: tuple[
    ipaddress.IPv4Network | ipaddress.IPv6Network, ...
] = (
    ipaddress.IPv4Network("192.88.99.0/24"),  # 6to4 relay anycast
    ipaddress.IPv6Network("5f00::/16"),  # IPv6 Segment Routing
    ipaddress.IPv6Network("2001:20::/28"),  # ORCHIDv2
)


DEFAULT_PORTS = {"http": 80, "https": 443}


def get_environment_proxy(url: str) -> str | None:
    """Return the per-protocol environment proxy for a URL unless no_proxy excludes its host."""
    parsed = urlparse(url)
    if parsed.scheme not in DEFAULT_PORTS:
        return None
    proxies = getproxies_environment()
    try:
        # HTTPX2 drops default ports from URLs, so compare against the effective port
        port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    except ValueError:
        # Invalid port, leave rejecting the URL to its validation
        return proxies.get(parsed.scheme)
    if _matches_no_proxy(parsed.hostname or "", port, proxies.get("no", "")):
        return None
    return proxies.get(parsed.scheme)


def _matches_no_proxy(host: str, port: int, no_proxy: str) -> bool:
    host = host.rstrip(".")
    address = _parse_ip(host)
    if address is None:
        host = _ascii_hostname(host)
    for item in no_proxy.lower().split(","):
        entry = item.strip()
        if entry == "*":
            return True
        # Bare IP addresses and networks, checked first as IPv6 ones contain colons
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            pass
        else:
            if address is not None and address in network:
                return True
            continue
        try:
            parsed = urlparse(f"//{entry}")
            entry_port = parsed.port
        except ValueError:
            # Skip malformed entries, such as an unclosed IPv6 bracket
            continue
        if not parsed.hostname or entry_port not in {None, port}:
            continue
        entry_host = parsed.hostname.strip(".")
        if address is not None:
            if _parse_ip(entry_host) == address:
                return True
            continue
        entry_host = _ascii_hostname(entry_host)
        if host == entry_host or host.endswith(f".{entry_host}"):
            return True
    return False


def _ascii_hostname(hostname: str) -> str:
    """Convert an internationalized domain name to its ASCII form for comparison."""
    try:
        # UTS #46 maps full-width dots to "." and keeps a trailing one
        return idna_encode(hostname, uts46=True).decode("ascii").rstrip(".")
    except (IDNAError, UnicodeError):
        return hostname.lower()


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _normalize_hostname(value: str) -> str:
    normalized = value.rstrip(".")
    if not normalized:
        return ""

    try:
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    else:
        return normalized

    if "://" not in normalized:
        normalized = f"//{normalized}"

    hostname = urlparse(normalized).hostname
    if hostname is None:
        return value.rstrip(".")
    return hostname.rstrip(".")


def _parse_hostname_ip(
    value: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    normalized = _normalize_hostname(value)

    if ip_address := _parse_ip(normalized):
        return ip_address

    try:
        packed = socket.inet_aton(normalized)
    except OSError:
        return None

    return ipaddress.IPv4Address(packed)


def _unwrap_ipv6_transition(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """
    Return the embedded IPv4 destination for an IPv6 transition address.

    Covers IPv4-mapped IPv6 (``::ffff:0:0/96``), IPv4-compatible IPv6
    (``::0.0.0.0/96``, deprecated by RFC 4291 but still routable on hosts
    that have not removed the configuration), and the well-known NAT64 prefix
    (``64:ff9b::/96`` per RFC 6052).  Returns the input unchanged when the
    address does not embed an IPv4 destination.

    Without this unwrap, ``ipaddress.IPv6Address.is_global`` classifies
    ``64:ff9b::/96`` as globally routable and the outbound-URL guard misses
    these forms when an attacker supplies a hostname whose AAAA record points
    at a wrapped private IPv4.
    """
    if not isinstance(address, ipaddress.IPv6Address):
        return address
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64_PREFIX:
        return ipaddress.IPv4Address(address.packed[-4:])
    if address in _IPV4_COMPAT:
        # ::N.N.N.N - skip the unspecified address (::), which is also
        # technically inside this /96 but is not an embedded IPv4 wrapper.
        embedded = ipaddress.IPv4Address(address.packed[-4:])
        if int(embedded) != 0:
            return embedded
    return address


def _is_public_ip(value: str) -> bool:
    address = _parse_ip(value)
    if address is None:
        return False
    return _is_global_address(address)


def _is_global_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if address.is_multicast:
        return False
    for network in _NON_PUBLIC_SPECIAL_USE_PREFIXES:
        if address.version == network.version and address in network:
            return False
    if isinstance(address, ipaddress.IPv6Address) and address in _SIXTOFOUR_PREFIX:
        return False
    if (
        isinstance(address, ipaddress.IPv6Address)
        and address in _NAT64_LOCAL_USE_PREFIX
    ):
        # Legacy compatibility: Python before 3.12.4 classified this local-use
        # NAT64 prefix as global. TODO: remove once support for those Python
        # versions is dropped.
        return False
    unwrapped = _unwrap_ipv6_transition(address)
    if unwrapped != address:
        return _is_global_address(unwrapped)
    return address.is_global


def validate_runtime_ip(value: str, *, allow_private_targets: bool = True) -> None:
    if allow_private_targets:
        return

    if not _is_public_ip(value):
        add_breadcrumb(category="outbound", message=f"Non-public address {value}")
        raise ValidationError(
            gettext(
                "This URL is prohibited because it points to an internal or non-public address."
            ),
            code="private_target",
        )


def validate_connected_peer(
    hostname: str,
    peer_ip: str | None,
    *,
    allow_private_targets: bool = True,
    private_allowlist: list[str] | tuple[str, ...] = (),
    used_proxy: bool = False,
) -> None:
    if allow_private_targets:
        return
    if used_proxy:
        return
    if is_allowlisted_hostname(hostname, private_allowlist):
        return

    if peer_ip is None:
        raise ValidationError(
            gettext(
                "This URL is prohibited because the connected peer address could not be determined."
            ),
            code="private_target",
        )

    validate_runtime_ip(peer_ip, allow_private_targets=allow_private_targets)


def is_allowlisted_hostname(
    hostname: str, private_allowlist: list[str] | tuple[str, ...]
) -> bool:
    return bool(private_allowlist) and validate_host(
        _normalize_hostname(hostname), private_allowlist
    )


def validate_untrusted_hostname(
    hostname: str,
    *,
    private_allowlist: list[str] | tuple[str, ...] = (),
) -> None:
    normalized = _normalize_hostname(hostname)
    if not normalized:
        raise ValidationError(
            gettext(
                "This URL is prohibited because it points to an internal or non-public address."
            ),
            code="private_target",
        )

    if is_allowlisted_hostname(normalized, private_allowlist):
        return

    if ip_address := _parse_hostname_ip(normalized):
        if not _is_global_address(ip_address):
            raise ValidationError(
                gettext(
                    "This URL is prohibited because it points to an internal or non-public address."
                ),
                code="private_target",
            )
        return

    lowered = normalized.lower()
    if lowered == "localhost" or lowered.endswith(LOCAL_HOST_SUFFIXES):
        raise ValidationError(
            gettext(
                "This URL is prohibited because it points to an internal or non-public address."
            ),
            code="private_target",
        )
    if "." not in normalized:
        raise ValidationError(
            gettext(
                "This URL is prohibited because it points to an internal or non-public address."
            ),
            code="private_target",
        )


def validate_outbound_url(
    value: str,
    *,
    allow_private_targets: bool = True,
    private_allowlist: list[str] | tuple[str, ...] = (),
) -> None:
    if allow_private_targets:
        return

    hostname = urlparse(value).hostname
    if not hostname:
        raise ValidationError(gettext("Could not parse URL."))

    validate_untrusted_hostname(hostname, private_allowlist=private_allowlist)


def validate_outbound_hostname(
    value: str,
    *,
    allow_private_targets: bool = True,
    private_allowlist: list[str] | tuple[str, ...] = (),
) -> None:
    if allow_private_targets:
        return

    validate_untrusted_hostname(value, private_allowlist=private_allowlist)


def validate_runtime_hostname(
    value: str, *, allow_private_targets: bool = True
) -> None:
    resolve_runtime_hostname(value, allow_private_targets=allow_private_targets)


def resolve_runtime_hostname(
    value: str, *, allow_private_targets: bool = True, timeout: float | None = None
) -> tuple[str, ...]:
    """Resolve a hostname and return all validated connection addresses."""
    resolution_hostname, result = _prepare_runtime_hostname(
        value, allow_private_targets=allow_private_targets
    )
    if resolution_hostname is None:
        return result

    addresses: Iterable[Any]
    try:
        if timeout is not None:
            addresses = _bounded_getaddrinfo(resolution_hostname, timeout)
        else:
            addresses = socket.getaddrinfo(
                resolution_hostname, None, type=socket.SOCK_STREAM
            )
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValidationError(
            gettext("Could not resolve the URL domain: {}").format(error),
            code="url_unresolved_with_error",
            params={"error": str(error)},
        ) from error

    return _validate_runtime_addresses(
        addresses, allow_private_targets=allow_private_targets
    )


def _bounded_getaddrinfo(
    hostname: str, timeout: float
) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    """Resolve in a process so a timeout cannot strand a resolver thread."""
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import json,socket,sys;print(json.dumps([item[4][0] for item in socket.getaddrinfo(sys.argv[1],None,type=socket.SOCK_STREAM)]))",
            hostname,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return [(0, 0, 0, "", (address, 0)) for address in json.loads(completed.stdout)]


async def async_resolve_runtime_hostname(
    value: str, *, allow_private_targets: bool = True
) -> tuple[str, ...]:
    """Asynchronously resolve all validated connection addresses."""
    resolution_hostname, result = _prepare_runtime_hostname(
        value, allow_private_targets=allow_private_targets
    )
    if resolution_hostname is None:
        return result

    try:
        addresses = await get_running_loop().getaddrinfo(
            resolution_hostname, None, type=socket.SOCK_STREAM
        )
    except OSError as error:
        raise ValidationError(
            gettext("Could not resolve the URL domain: {}").format(error),
            code="url_unresolved_with_error",
            params={"error": str(error)},
        ) from error

    return _validate_runtime_addresses(
        addresses, allow_private_targets=allow_private_targets
    )


def _prepare_runtime_hostname(
    value: str, *, allow_private_targets: bool
) -> tuple[str | None, tuple[str, ...]]:
    if allow_private_targets:
        return None, ()

    normalized = _normalize_hostname(value)

    if ip_address := _parse_hostname_ip(normalized):
        validate_runtime_ip(
            str(ip_address), allow_private_targets=allow_private_targets
        )
        return None, (str(ip_address),)

    try:
        return idna_encode(normalized, uts46=True).decode("ascii"), ()
    except (IDNAError, UnicodeError) as error:
        raise ValidationError(
            gettext("Could not resolve the URL domain: {}").format(error),
            code="url_unresolved_with_error",
            params={"error": str(error)},
        ) from error


def _validate_runtime_addresses(
    addresses: Iterable[Any], *, allow_private_targets: bool
) -> tuple[str, ...]:
    result: list[str] = []
    for _family, _type, _proto, _canonname, sockaddr in addresses:
        address = sockaddr[0]
        if isinstance(address, str) and address not in result:
            validate_runtime_ip(address, allow_private_targets=allow_private_targets)
            result.append(address)
    if not result:
        raise ValidationError(
            gettext("Could not resolve the URL domain."), code="url_unresolved"
        )
    return tuple(result)


def validate_runtime_url(value: str, *, allow_private_targets: bool = True) -> None:
    if allow_private_targets:
        return

    hostname = urlparse(value).hostname
    if not hostname:
        raise ValidationError(gettext("Could not parse URL."))

    validate_runtime_hostname(hostname, allow_private_targets=allow_private_targets)
