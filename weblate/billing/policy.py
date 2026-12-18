# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Optional integration policy for commercial billing operations."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.exceptions import PermissionDenied

if TYPE_CHECKING:
    from types import ModuleType

    from weblate.auth.models import User
    from weblate.billing.models import Billing


def provider_module() -> ModuleType | None:
    name = getattr(settings, "BILLING_POLICY", None)
    return import_module(name) if name else None


def configured() -> bool:
    return provider_module() is not None


def allows_local(billing: Billing) -> bool:
    """Call on a freshly locked billing before a commercial mutation."""
    provider = provider_module()
    return provider is None or provider.allows_local(billing) is True


def require_local(billing: Billing) -> None:
    if not allows_local(billing):
        raise PermissionDenied


def presentation(billing: Billing, user: User) -> dict[str, object]:
    provider = provider_module()
    if provider is None:
        return {}
    state = provider.authority(billing)
    if state == "local" and allows_local(billing):
        return {}
    return {
        "protected_billing": True,
        "checkout_url": provider.checkout_url(billing, user)
        if state in {"reserved", "external"}
        else None,
    }
