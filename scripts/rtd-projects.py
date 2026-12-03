#!/usr/bin/env python3

# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronize Weblate's documentation projects on Read the Docs."""

from __future__ import annotations

import argparse
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urljoin, urlsplit

import httpx2
from weblate_language_data.docs import DOCUMENTATION_LANGUAGES

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

RTD_ORIGIN = "https://app.readthedocs.org"
PROJECTS = f"{RTD_ORIGIN}/api/v3/projects/"
MAIN_SLUG = "weblate"
STATS = "https://hosted.weblate.org/api/components/weblate/documentation/statistics/"
TOKEN_FILE = Path("~/.config/readthedocs.token")
RELEASE_TAG_PATTERN = r"^weblate-\d+\.\d+(?:\.\d+)?$"
CREATE_METADATA = ("homepage", "programming_language", "tags", "readthedocs_yaml_path")
SYNC_METADATA = (*CREATE_METADATA, "default_branch", "default_version")

type JSON = dict[str, Any]


class SyncError(Exception):
    """An API response or project conflict requires maintainer attention."""


def _authorization(path: Path) -> dict[str, str]:
    token = path.expanduser().read_text(encoding="utf-8").strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        msg = "The Read the Docs token file must contain one nonempty ASCII token."
        raise SyncError(msg)
    return {"Authorization": f"Token {token}"}


def _pages(client: httpx2.Client, url: str) -> Iterator[JSON]:
    origin = urlsplit(url).netloc
    seen = set()
    while url:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != origin or url in seen:
            msg = f"Invalid pagination link for {origin}"
            raise SyncError(msg)
        seen.add(url)
        page = client.get(url).raise_for_status().json()
        yield from page["results"]
        url = urljoin(url, page["next"]) if page["next"] else ""


def _normalize(code: str) -> str:
    return code.lower().replace("_", "-")


def _rtd_language(code: str) -> str:
    normalized = _normalize(code)
    # The existing Norwegian project uses 'no'; RTD also accepts 'nb-no'.
    if normalized == "nb-no":
        return "no"
    return _normalize(DOCUMENTATION_LANGUAGES.get(normalized, normalized))


def _eligible_languages(client: httpx2.Client, source: str) -> dict[str, list[str]]:
    eligible: dict[str, list[str]] = {}
    for row in sorted(_pages(client, STATS), key=itemgetter("code")):
        code = row["code"]
        language = _rtd_language(code)
        if language != source and row["translated_percent"] > 50:
            print(f"{code}: {row['translated_percent']}% translated")
            eligible.setdefault(language, []).append(code)
    return eligible


def _parent(project: JSON) -> str | None:
    parent = project["translation_of"]
    return parent["slug"] if isinstance(parent, dict) else parent


def _project_url(slug: str) -> str:
    return f"{PROJECTS}{quote(slug, safe='')}/"


def _repository(project: JSON) -> tuple[str, str]:
    repo = project["repository"]
    url = repo["url"].rstrip("/").removesuffix(".git")
    for prefix in ("https://github.com/", "ssh://git@github.com/", "git@github.com:"):
        if url.lower().startswith(prefix):
            return repo["type"], f"github.com/{url[len(prefix) :].lower()}"
    return repo["type"], url


def _find_project(
    client: httpx2.Client,
    main_project: JSON,
    linked: list[JSON],
    inventory: list[JSON],
    language: str,
) -> JSON | None:
    expected_slug = f"{MAIN_SLUG}-{language}"
    if linked:
        candidates = linked
    else:
        candidates = []
        for project in inventory:
            slug = project["slug"]
            if slug == MAIN_SLUG:
                continue
            if not (
                slug.startswith(f"{MAIN_SLUG}-")
                or project["name"].startswith("Weblate (")
            ):
                continue
            if _rtd_language(project["language"]["code"]) == language:
                candidates.append(project)
            elif slug == expected_slug:
                msg = f"{slug} has a different language"
                raise SyncError(msg)

    if len(candidates) > 1:
        slugs = ", ".join(sorted(project["slug"] for project in candidates))
        msg = f"multiple matching projects ({slugs})"
        raise SyncError(msg)
    if candidates:
        project = candidates[0]
        if _repository(project) != _repository(main_project):
            msg = f"{project['slug']} uses a different repository"
            raise SyncError(msg)
        parent = _parent(project)
        if parent not in {None, MAIN_SLUG}:
            msg = f"{project['slug']} is already linked to {parent}"
            raise SyncError(msg)
        return project

    # The inventory only contains projects this account administers.
    response = client.get(_project_url(expected_slug))
    if response.status_code != 404:
        response.raise_for_status()
        msg = f"{expected_slug} already exists outside the authenticated inventory"
        raise SyncError(msg)
    return None


def _metadata(project: JSON) -> JSON:
    return {
        "homepage": project["homepage"] or "",
        "programming_language": project["programming_language"]["code"],
        "tags": sorted(set(project["tags"])),
        # RTD projects can represent the default config lookup as null or blank.
        "readthedocs_yaml_path": project["readthedocs_yaml_path"] or None,
        "default_branch": project["default_branch"],
        "default_version": project["default_version"],
    }


def _version_url(slug: str, version: str) -> str:
    return f"{_project_url(slug)}versions/{quote(version, safe='')}/"


def _sync_metadata(
    client: httpx2.Client, expected: JSON, project: JSON, *, apply: bool
) -> None:
    slug = project["slug"]
    current = _metadata(project)
    changes = {
        field: expected[field]
        for field in SYNC_METADATA
        if current[field] != expected[field]
    }
    if "default_version" in changes:
        version = changes["default_version"]
        response = client.get(_version_url(slug, version))
        if (
            response.status_code == 404
            or not response.raise_for_status().json()["active"]
        ):
            print(f"{slug}: default version {version} is unavailable, deferring update")
            del changes["default_version"]
    if changes:
        action = "Updating" if apply else "Would update"
        print(f"{action} {slug}: {', '.join(changes)}")
        if apply:
            client.patch(_project_url(slug), json=changes).raise_for_status()


def _print_release_status(
    client: httpx2.Client, slug: str, release: str, *, review_rules: bool = False
) -> None:
    url = _version_url(slug, release)
    response = client.get(url)
    inactive = False
    if response.status_code == 404:
        status = "version missing"
    elif not response.raise_for_status().json()["active"]:
        status = "version inactive"
        inactive = True
    else:
        builds = (
            client.get(f"{url}builds/", params={"limit": 1}).raise_for_status().json()
        )
        latest = next(iter(builds["results"]), None)
        if latest is None:
            status = "no build"
        elif latest["state"]["code"] == "cancelled":
            status = "latest build cancelled"
        elif latest["state"]["code"] != "finished":
            status = "latest build pending"
        else:
            status = (
                "latest build succeeded" if latest["success"] else "latest build failed"
            )
    print(f"{slug}: {release}: {status}")
    if review_rules or inactive:
        print(
            f"{slug}: check the release tag activation rule under Automation Rules "
            f"({RTD_ORIGIN}/dashboard/{quote(slug, safe='')}/rules/)."
        )
    if review_rules:
        print(
            '  If missing, add an enabled rule named "Build docs for releases". '
            f"Select Tag and Custom match, enter {RELEASE_TAG_PATTERN}, "
            "leave the webhook filters blank, and select Activate version."
        )


def _link_instructions(slug: str) -> None:
    print(
        f"{slug}: add this project under Translations in the {MAIN_SLUG} dashboard "
        f"({RTD_ORIGIN}/dashboard/{MAIN_SLUG}/translations/)."
    )


def _sync_language(
    client: httpx2.Client,
    main_project: JSON,
    inventory: list[JSON],
    linked: list[JSON],
    language: str,
    release: str,
    *,
    apply: bool,
) -> None:
    project = _find_project(client, main_project, linked, inventory, language)
    expected = _metadata(main_project)
    if project is None:
        name = f"Weblate ({language})"
        if not apply:
            print(
                f"Would create {name}. Add it under Translations and set up "
                "the release tag activation rule after creation."
            )
            return
        print(f"Creating {name}")
        payload = {
            "name": name,
            "language": language,
            "repository": main_project["repository"],
            **{field: expected[field] for field in CREATE_METADATA},
        }
        project = client.post(PROJECTS, json=payload).raise_for_status().json()

    slug = project["slug"]
    needs_link = not linked and _parent(project) != MAIN_SLUG
    if needs_link:
        _link_instructions(slug)
    _sync_metadata(client, expected, project, apply=apply)
    _print_release_status(client, slug, release, review_rules=needs_link)


def _report_error(context: str, exc: Exception) -> None:
    if isinstance(exc, httpx2.RequestError):
        context = f"{context}: {exc.request.method} {exc.request.url}"
    print(f"{context}: {exc}", file=sys.stderr)
    if isinstance(exc, httpx2.HTTPStatusError) and exc.response.status_code == 400:
        print(exc.response.text[:500], file=sys.stderr)


def sync_projects(
    rtd: httpx2.Client, hosted: httpx2.Client, release: str, *, apply: bool
) -> int:
    """Preview or apply the project sync and report release build status."""
    main_project = rtd.get(_project_url(MAIN_SLUG)).raise_for_status().json()
    source = _rtd_language(main_project["language"]["code"])
    print("Documentation translations above 50%:")
    eligible = _eligible_languages(hosted, source)
    inventory = list(_pages(rtd, f"{PROJECTS}?limit=100"))
    linked: dict[str, list[JSON]] = {}
    for project in _pages(rtd, f"{_project_url(MAIN_SLUG)}translations/?limit=100"):
        language = _rtd_language(project["language"]["code"])
        linked.setdefault(language, []).append(project)

    failed = False
    try:
        _print_release_status(rtd, MAIN_SLUG, release)
    except (httpx2.HTTPError, KeyError, ValueError) as exc:
        _report_error(MAIN_SLUG, exc)
        failed = True
    for language in sorted((eligible.keys() | linked.keys()) - {source}):
        if len(eligible.get(language, [])) > 1 and language not in linked:
            locales = ", ".join(eligible[language])
            print(
                f"{language}: multiple eligible locales map to this language ({locales})",
                file=sys.stderr,
            )
            failed = True
            continue
        try:
            _sync_language(
                rtd,
                main_project,
                inventory,
                linked.get(language, []),
                language,
                release,
                apply=apply,
            )
        except (httpx2.HTTPError, SyncError, KeyError, ValueError) as exc:
            _report_error(language, exc)
            failed = True
    return int(failed)


def _latest_release() -> str:
    return subprocess.run(
        # ruff: ignore[start-process-with-partial-path]
        ["git", "describe", "--tags", "--abbrev=0", "--match", "weblate-*"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command-line helper."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Create and update Read the Docs projects"
    )
    args = parser.parse_args(argv)
    try:
        auth = _authorization(TOKEN_FILE)
        release = _latest_release()
        with (
            httpx2.Client(
                timeout=15, headers={"Accept": "application/json", **auth}
            ) as rtd,
            httpx2.Client(timeout=15, headers={"Accept": "application/json"}) as hosted,
        ):
            return sync_projects(rtd, hosted, release, apply=args.apply)
    except (
        OSError,
        subprocess.SubprocessError,
        httpx2.HTTPError,
        SyncError,
        KeyError,
        ValueError,
    ) as exc:
        _report_error("Read the Docs sync", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
