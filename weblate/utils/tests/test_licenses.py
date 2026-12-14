# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later


from pathlib import Path
from stat import S_IFREG
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from weblate.utils.licenses import (
    MAX_LICENSE_BYTES,
    MAX_LICENSE_CANDIDATES,
    detect_license,
)


class LicenseDetectTestCase(SimpleTestCase):
    def test_none(self) -> None:
        self.assertIsNone(detect_license(Path(__file__)))

    def test_weblate(self) -> None:
        self.assertEqual(
            "GPL-3.0-only",
            detect_license(Path(__file__).parent.parent.parent.parent),
        )

    def test_threshold(self) -> None:
        # Because of too high threshold this ignores the LICENSE file
        # and picks one of the files in the LICENSES folder.
        self.assertEqual(
            "Apache-2.0",
            detect_license(Path(__file__).parent.parent.parent.parent, threshold=100),
        )

    def test_candidate_budget(self) -> None:
        with TemporaryDirectory() as directory:
            licenses = Path(directory) / "LICENSES"
            licenses.mkdir()
            for index in range(MAX_LICENSE_CANDIDATES + 10):
                (licenses / f"candidate-{index:03}").write_text("no license")
            match = Mock(score=0.1)
            match.name = "Unknown"
            with patch(
                "weblate.utils.licenses.identify", return_value=match
            ) as identify:
                self.assertEqual(detect_license(Path(directory)), "Unknown")
        self.assertEqual(identify.call_count, MAX_LICENSE_CANDIDATES)

    def test_oversized_file_is_skipped(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "LICENSE").write_bytes(b"x" * (MAX_LICENSE_BYTES + 1))
            (root / "COPYING").write_text("small license")
            match = Mock(score=1.0)
            match.name = "Expected"
            with patch(
                "weblate.utils.licenses.identify", return_value=match
            ) as identify:
                self.assertEqual(detect_license(root), "Expected")
        identify.assert_called_once_with("small license")

    def test_oversized_files_consume_candidate_budget(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            licenses = root / "LICENSES"
            licenses.mkdir()
            candidates = []
            for index in range(MAX_LICENSE_CANDIDATES):
                candidate = licenses / f"candidate-{index:03}"
                candidate.write_bytes(b"x" * (MAX_LICENSE_BYTES + 1))
                candidates.append(candidate)
            valid = licenses / "candidate-999"
            valid.write_text("valid license")
            fake_root = Mock()
            fake_root.glob.side_effect = lambda mask: (
                [*candidates, valid] if mask == "LICENSES/*" else []
            )
            with patch("weblate.utils.licenses.identify") as identify:
                self.assertIsNone(detect_license(fake_root))
        identify.assert_not_called()

    def test_changed_file_still_has_bounded_read(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "LICENSE").write_bytes(b"x" * (MAX_LICENSE_BYTES + 1))
            with (
                patch(
                    "weblate.utils.licenses.os.fstat",
                    return_value=SimpleNamespace(st_mode=S_IFREG, st_size=0),
                ),
                patch("weblate.utils.licenses.identify") as identify,
            ):
                self.assertIsNone(detect_license(root))
        identify.assert_not_called()
