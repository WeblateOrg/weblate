# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the installed PO merge driver."""

from __future__ import annotations

import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase


class GettextPOMergeDriverTest(SimpleTestCase):
    def test_fallback_treats_header_as_literal_text(self) -> None:
        driver = Path(__file__).resolve().parents[2] / "examples/git-merge-gettext-po"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binaries = root / "bin"
            binaries.mkdir()
            for name in ("mktemp", "cat", "rm", "grep", "sed"):
                executable = shutil.which(name)
                if executable is None:
                    self.fail(f"Missing required executable: {name}")
                (binaries / name).symlink_to(executable)
            git = binaries / "git"
            git.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            git.chmod(0o755)

            base = root / "base.po"
            local = root / "local.po"
            other = root / "other.po"
            marker = root / "unexpected"
            old_header = '"POT-Creation-Date: old\\n"'
            header = f'"POT-Creation-Date: $(touch {marker})\\"/e;# / & \\\\n"'
            for path in (base, local):
                path.write_text(f"{old_header}\n", encoding="utf-8")
            other.write_text(f"{header}\n{old_header}\n", encoding="utf-8")

            result = subprocess.run(
                [str(driver), str(base), str(local), str(other), "messages.po"],
                check=False,
                capture_output=True,
                text=True,
                cwd=root,
                env={**os.environ, "PATH": str(binaries), "WEBLATE_MERGE_SKIP": ""},
                timeout=10,
            )

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(local.read_text(encoding="utf-8"), f"{header}\n")
            self.assertEqual(base.read_text(encoding="utf-8"), f"{header}\n")
            self.assertFalse(marker.exists())
