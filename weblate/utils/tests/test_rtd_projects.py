# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest

if TYPE_CHECKING:
    from types import ModuleType

    from pytest import CaptureFixture, MonkeyPatch

RELEASE = "weblate-2026.11.2"
PROJECTS = "/api/v3/projects/"
REPO = {"url": "https://github.com/WeblateOrg/weblate.git", "type": "git"}
AUTHORIZATION = "Token test-token"


@pytest.fixture(scope="module", name="script")
def load_rtd_script() -> ModuleType:
    path = Path(__file__).resolve().parents[3] / "scripts" / "rtd-projects.py"
    spec = importlib.util.spec_from_file_location("rtd_projects", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def project(
    slug: str, language: str, *, parent: str | dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "name": "Weblate" if slug == "weblate" else f"Weblate ({language})",
        "slug": slug,
        "language": {"code": language},
        "translation_of": parent,
        "repository": REPO,
        "homepage": "https://weblate.org/",
        "programming_language": {"code": "py", "name": "Python"},
        "tags": ["translation", "python"],
        "readthedocs_yaml_path": None,
        "default_branch": "main",
        "default_version": "latest",
    }


def page(results: list[dict[str, Any]], next_url: str | None = None) -> httpx2.Response:
    return httpx2.Response(200, json={"results": results, "next": next_url})


class SyncAPI:
    def __init__(self) -> None:
        self.projects = {"weblate": project("weblate", "en")}
        self.linked: list[str] = []
        self.stats: list[dict[str, Any]] = []
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.release_versions: dict[str, bool] = {"weblate": True}
        self.builds: dict[str, list[dict[str, Any]]] = {}
        self.fail_patch: set[str] = set()
        self.unmanaged: set[str] = set()

    def add(self, slug: str, language: str, *, linked: bool = False) -> dict[str, Any]:
        details = project(
            slug, language, parent={"slug": "weblate"} if linked else None
        )
        self.projects[slug] = details
        if linked:
            self.linked.append(slug)
        return details

    def hosted(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "hosted.weblate.org"
        assert request.method == "GET"
        assert "Authorization" not in request.headers
        if request.url.params.get("page") == "2":
            return page(self.stats[1:])
        return page(self.stats[:1], "?page=2")

    def rtd(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "app.readthedocs.org"
        assert request.headers["Authorization"] == AUTHORIZATION
        path = request.url.path
        if request.method != "GET":
            payload = json.loads(request.content)
            self.writes.append((request.method, path, payload))
            if request.method == "POST":
                assert path == PROJECTS
                language = payload["language"]
                # The server's returned slug can differ from the expected one.
                slug = f"weblate-localized-{language}"
                assert slug not in self.projects
                created = self.add(slug, language)
                created["default_branch"] = "master"
                self._update(created, payload)
                return httpx2.Response(201, json=created)
            assert request.method == "PATCH"
            slug = path.removeprefix(PROJECTS).strip("/")
            if slug in self.fail_patch:
                return httpx2.Response(403)
            self._update(self.projects[slug], payload)
            return httpx2.Response(204)
        if path == PROJECTS:
            if request.url.params.get("offset") != "1":
                return page([self.projects["weblate"]], f"{PROJECTS}?offset=1")
            return page(
                [
                    details
                    for slug, details in self.projects.items()
                    if slug != "weblate" and slug not in self.unmanaged
                ]
            )
        if path == f"{PROJECTS}weblate/translations/":
            if request.url.params.get("offset") != "1":
                return page(
                    [self.projects[slug] for slug in self.linked[:1]],
                    f"https://app.readthedocs.org{path}?offset=1",
                )
            return page([self.projects[slug] for slug in self.linked[1:]])

        slug, _, resource = path.removeprefix(PROJECTS).partition("/")
        if not resource:
            if slug in self.projects:
                return httpx2.Response(200, json=self.projects[slug])
        elif resource == f"versions/{RELEASE}/" and slug in self.release_versions:
            return httpx2.Response(200, json={"active": self.release_versions[slug]})
        elif resource == f"versions/{RELEASE}/builds/":
            assert request.url.params["limit"] == "1"
            return page(self.builds.get(slug, []))
        return httpx2.Response(404)

    @staticmethod
    def _update(project_data: dict[str, Any], payload: dict[str, Any]) -> None:
        project_data.update(payload)
        for field in ("language", "programming_language"):
            if field in payload:
                project_data[field] = {"code": payload[field]}

    def run(self, script: ModuleType, *, apply: bool = False) -> int:
        with (
            httpx2.Client(transport=httpx2.MockTransport(self.hosted)) as hosted,
            httpx2.Client(
                headers={"Authorization": AUTHORIZATION},
                transport=httpx2.MockTransport(self.rtd),
            ) as rtd,
        ):
            return script.sync_projects(rtd, hosted, RELEASE, apply=apply)


def test_preview(script: ModuleType, capsys: CaptureFixture[str]) -> None:
    api = SyncAPI()
    api.stats = [
        {"code": code, "translated_percent": percent}
        for code, percent in (
            ("en", 100),
            ("de", 50),
            ("mk", 50.1),
            ("zh_Hans", 78),
            ("nb_NO", 85),
        )
    ]
    api.add("weblate-zh-hans", "zh-cn", linked=True)["default_version"] = "stable"
    api.add("weblate-nb-no", "no", linked=True)
    api.add("weblate-fr", "fr", linked=True)["tags"] = ["old"]
    api.add("unrelated-mk", "mk")["name"] = "Other documentation"

    assert api.run(script) == 0
    assert not api.writes
    output = capsys.readouterr().out
    assert "en: 100%" not in output
    assert "de: 50%" not in output
    assert "mk: 50.1% translated" in output
    assert "Would create Weblate (mk)" in output
    assert "release tag activation rule after creation" in output
    assert "Would create Weblate (zh-cn)" not in output
    assert "Would create Weblate (no)" not in output
    assert "weblate-zh-hans: default version latest is unavailable" in output
    assert "Would update weblate-fr: tags" in output


def test_apply_and_rerun(script: ModuleType, capsys: CaptureFixture[str]) -> None:
    api = SyncAPI()
    api.stats = [
        {"code": "pt_BR", "translated_percent": 65},
        {"code": "vi", "translated_percent": 75},
    ]
    api.add("weblate-pt-br", "pt-br", linked=True).update(
        {
            "programming_language": {"code": "js"},
            "homepage": None,
            "tags": ["python", "translation"],
        }
    )

    assert api.run(script, apply=True) == 0
    assert api.writes == [
        (
            "PATCH",
            f"{PROJECTS}weblate-pt-br/",
            {"homepage": "https://weblate.org/", "programming_language": "py"},
        ),
        (
            "POST",
            PROJECTS,
            {
                "name": "Weblate (vi)",
                "language": "vi",
                "repository": REPO,
                "homepage": "https://weblate.org/",
                "programming_language": "py",
                "tags": ["python", "translation"],
                "readthedocs_yaml_path": None,
            },
        ),
        ("PATCH", f"{PROJECTS}weblate-localized-vi/", {"default_branch": "main"}),
    ]
    output = capsys.readouterr().out
    assert "weblate-localized-vi: add this project under Translations" in output
    assert "https://app.readthedocs.org/dashboard/weblate/translations/" in output
    assert "https://app.readthedocs.org/dashboard/weblate-localized-vi/rules/" in output
    assert 'add an enabled rule named "Build docs for releases"' in output
    assert r"Tag and Custom match, enter ^weblate-\d+\.\d+(?:\.\d+)?$" in output
    assert "leave the webhook filters blank, and select Activate version" in output

    api.writes.clear()
    assert api.run(script, apply=True) == 0
    assert not api.writes
    assert (
        "weblate-localized-vi: add this project under Translations"
        in capsys.readouterr().out
    )


def test_conflicts_and_partial_failure(
    script: ModuleType, capsys: CaptureFixture[str]
) -> None:
    api = SyncAPI()
    api.stats = [
        {"code": code, "translated_percent": 80}
        for code in ("es", "id", "ja", "mk", "ro", "uk", "vi")
    ]
    api.add("weblate-es", "es")["translation_of"] = "another-project"
    api.add("weblate-id", "id")["repository"] = {
        **REPO,
        "url": "https://github.com/other/docs",
    }
    api.add("weblate-ja", "sr")
    api.add("weblate-ro", "ro")
    api.add("weblate-ro-alternate", "ro")
    api.add("weblate-uk", "uk")
    api.unmanaged.add("weblate-uk")
    api.fail_patch.add("weblate-localized-mk")

    assert api.run(script, apply=True) == 1
    error = capsys.readouterr().err
    assert "es: weblate-es is already linked to another-project" in error
    assert "id: weblate-id uses a different repository" in error
    assert "ja: weblate-ja has a different language" in error
    assert "mk: Client error '403 Forbidden'" in error
    assert "ro: multiple matching projects" in error
    assert "uk: weblate-uk already exists outside the authenticated inventory" in error
    assert api.projects["weblate-localized-vi"]["default_branch"] == "main"

    api.fail_patch.clear()
    api.writes.clear()
    assert api.run(script, apply=True) == 1
    assert api.writes == [
        ("PATCH", f"{PROJECTS}weblate-localized-mk/", {"default_branch": "main"})
    ]


def test_release_states(script: ModuleType, capsys: CaptureFixture[str]) -> None:
    api = SyncAPI()
    for language in ("ca", "de", "es", "fr", "hu", "id"):
        api.add(f"weblate-{language}", language, linked=True)
    api.release_versions.update(
        {
            "weblate-ca": False,
            **dict.fromkeys(
                ("weblate-de", "weblate-es", "weblate-fr", "weblate-hu"), True
            ),
        }
    )
    api.builds = {
        "weblate": [{"state": {"code": "finished"}, "success": True}],
        "weblate-es": [{"state": {"code": "building"}}],
        "weblate-fr": [{"state": {"code": "finished"}, "success": False}],
        "weblate-hu": [{"state": {"code": "cancelled"}}],
    }

    assert api.run(script, apply=True) == 0
    assert not api.writes
    output = capsys.readouterr().out
    for slug, status in (
        ("weblate", "latest build succeeded"),
        ("weblate-ca", "version inactive"),
        ("weblate-de", "no build"),
        ("weblate-es", "latest build pending"),
        ("weblate-fr", "latest build failed"),
        ("weblate-hu", "latest build cancelled"),
        ("weblate-id", "version missing"),
    ):
        assert f"{slug}: {RELEASE}: {status}" in output
    assert "https://app.readthedocs.org/dashboard/weblate-ca/rules/" in output
    assert "https://app.readthedocs.org/dashboard/weblate-hu/rules/" not in output


def test_default_config_path_matches_blank(script: ModuleType) -> None:
    api = SyncAPI()
    api.add("weblate-de", "de", linked=True)["readthedocs_yaml_path"] = ""
    api.add("weblate-fr", "fr", linked=True)["readthedocs_yaml_path"] = (
        "docs/.readthedocs.yaml"
    )

    assert api.run(script, apply=True) == 0
    assert api.writes == [
        ("PATCH", f"{PROJECTS}weblate-fr/", {"readthedocs_yaml_path": None})
    ]


def test_token_file_strips_line_endings(
    script: ModuleType,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    token = tmp_path / "readthedocs.token"
    monkeypatch.setattr(script, "TOKEN_FILE", token)
    monkeypatch.setattr(script, "_latest_release", lambda: RELEASE)
    api = SyncAPI()
    http_client = httpx2.Client

    def client(*, timeout: int, headers: dict[str, str]) -> httpx2.Client:
        transport = api.rtd if "Authorization" in headers else api.hosted
        return http_client(
            timeout=timeout, headers=headers, transport=httpx2.MockTransport(transport)
        )

    monkeypatch.setattr(script.httpx2, "Client", client)
    token.write_bytes(b" test-token\r\n")
    assert script.main([]) == 0

    for malformed in (b"\n", b"broken\ntoken\n", b"broken\x00token"):
        token.write_bytes(malformed)
        assert script.main([]) == 1
        assert "one nonempty ASCII token" in capsys.readouterr().err


def test_pagination_refuses_external_links(script: ModuleType) -> None:
    api = SyncAPI()

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "app.readthedocs.org"
        if request.url.path == PROJECTS:
            return page([], "https://example.com/next-page")
        return api.rtd(request)

    with (
        httpx2.Client(transport=httpx2.MockTransport(api.hosted)) as hosted,
        httpx2.Client(
            headers={"Authorization": AUTHORIZATION},
            transport=httpx2.MockTransport(handle),
        ) as rtd,
        pytest.raises(script.SyncError, match="Invalid pagination link"),
    ):
        script.sync_projects(rtd, hosted, RELEASE, apply=True)
    assert not api.writes
