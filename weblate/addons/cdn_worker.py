# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Resource-limited HTML extraction for the localization CDN add-on."""

from __future__ import annotations

import json
import resource
import sys

CPU_LIMIT = 20
MEMORY_LIMIT = 1024 * 1024 * 1024
OUTPUT_LIMIT = 32 * 1024 * 1024
IGNORED_TAGS = {"script", "style"}


def extract_request() -> dict[str, list[str] | str]:
    """Extract simple text selected from an HTML document."""
    from lxml import html  # ruff: ignore[import-outside-top-level]

    request = json.loads(sys.stdin.buffer.read())
    document = html.fromstring(request["content"])
    strings = []
    for element in document.cssselect(request["css_selector"]):
        text = element.text
        if len(element) or element.tag in IGNORED_TAGS or not text or not text.strip():
            continue
        strings.append(text)
    return {"strings": strings}


def main() -> None:
    """Apply limits before loading the native HTML parser."""
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_LIMIT,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_LIMIT,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        response = extract_request()
    except Exception as error:
        response = {"error": str(error)[:4096]}
    sys.stdout.write(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    main()
