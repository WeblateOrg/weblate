# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Convert colors between formats."""

from __future__ import annotations

from django import template

register = template.Library()


@register.filter
def hex_to_rgb(value: str) -> str:
    return ", ".join(
        map(str, tuple(int(value.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4)))
    )


@register.filter
def darken(value: str, amount: float = 0.6) -> str:
    """Return a darker shade of the given hex color."""
    channels = (int(value.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4))
    r, g, b = (min(255, max(0, round(channel * amount))) for channel in channels)
    return f"#{r:02x}{g:02x}{b:02x}"


@register.filter
def lighten(value: str, amount: float = 0.4) -> str:
    """Return a lighter shade of the given hex color."""
    channels = (int(value.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4))
    r, g, b = (
        min(255, max(0, round(channel + (255 - channel) * amount)))
        for channel in channels
    )
    return f"#{r:02x}{g:02x}{b:02x}"
