# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Resource limits for compressed format conversion."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from translate.storage.base import ParseError
from translate.storage.extraction_limits import ExtractionBudget

from weblate.formats.convert import IDMLFormat, OpenDocumentFormat
from weblate.trans.tests.utils import get_test_file


def test_odf_conversion_rejects_many_paragraphs() -> None:
    start = (
        "<office:document-content "
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        "<office:body><office:text>"
    )
    paragraphs = "".join(f"<text:p>Unique sentence {i}</text:p>" for i in range(50_001))
    xml = (
        start + paragraphs + "</office:text></office:body></office:document-content>"
    ).encode()
    archive = BytesIO()
    with ZipFile(archive, "w", ZIP_DEFLATED) as output:
        output.writestr("content.xml", xml)
    archive.seek(0)

    with pytest.raises(ParseError, match="element extraction limit"):
        object.__new__(OpenDocumentFormat).convertfile(archive, None)


def test_idml_conversion_uses_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "weblate.formats.convert.make_extraction_budget",
        lambda: ExtractionBudget(max_xml_bytes=1),
    )
    content = Path(get_test_file("en.idml")).read_bytes()
    with pytest.raises(ParseError, match="byte extraction limit"):
        object.__new__(IDMLFormat).convertfile(BytesIO(content), None)


def test_odf_conversion_checks_whole_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "weblate.formats.convert.make_extraction_budget",
        lambda: ExtractionBudget(max_archive_members=1),
    )
    archive = BytesIO()
    with ZipFile(archive, "w") as output:
        output.writestr("content.xml", b"<document/>")
        output.writestr("untranslated.bin", b"unused")
    archive.seek(0)

    with pytest.raises(ParseError, match="member limit"):
        object.__new__(OpenDocumentFormat).convertfile(archive, None)


def test_idml_conversion_checks_unselected_archive_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "weblate.formats.convert.make_extraction_budget",
        lambda: ExtractionBudget(max_archive_bytes=10),
    )
    archive = BytesIO()
    with ZipFile(archive, "w") as output:
        output.writestr("untranslated.bin", b"x" * 11)
    archive.seek(0)

    with pytest.raises(ParseError, match="byte limit"):
        object.__new__(IDMLFormat).convertfile(archive, None)


@pytest.mark.parametrize(
    ("format_class", "translate_name", "write_name"),
    [
        (OpenDocumentFormat, "translate_odf", "write_odf"),
        (IDMLFormat, "translate_idml", "write_idml"),
    ],
)
def test_archive_save_shares_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    format_class: type[OpenDocumentFormat | IDMLFormat],
    translate_name: str,
    write_name: str,
) -> None:
    template = tmp_path / "template.zip"
    with ZipFile(template, "w") as archive:
        archive.writestr("Stories/test.xml", b"<Story/>")
    budget = ExtractionBudget(max_archive_bytes=10)
    translate = Mock(return_value={})
    write = Mock()
    monkeypatch.setattr(
        "weblate.formats.convert.make_extraction_budget", lambda: budget
    )
    monkeypatch.setattr(f"weblate.formats.convert.{translate_name}", translate)
    monkeypatch.setattr(f"weblate.formats.convert.{write_name}", write)
    instance = Mock(get_template_filename=Mock(return_value=str(template)))
    instance.all_units = []

    format_class.save_content(instance, BytesIO())

    assert translate.call_args.kwargs["budget"] is budget
    assert write.call_args.kwargs["budget"] is budget


def test_idml_save_checks_members_before_collecting_stories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    template = tmp_path / "template.idml"
    with ZipFile(template, "w") as archive:
        archive.writestr("Stories/one.xml", b"<Story/>")
        archive.writestr("untranslated.bin", b"unused")
    translate = Mock()
    monkeypatch.setattr(
        "weblate.formats.convert.make_extraction_budget",
        lambda: ExtractionBudget(max_archive_members=1),
    )
    monkeypatch.setattr("weblate.formats.convert.translate_idml", translate)
    instance = Mock(get_template_filename=Mock(return_value=str(template)))

    with pytest.raises(ParseError, match="member limit"):
        IDMLFormat.save_content(instance, BytesIO())
    translate.assert_not_called()
