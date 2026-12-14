# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Mercurial extension which makes Mercurial not read the checkout ignore file.

The ``.hgignore`` file is repository content. Its ``include:`` directives can
make Mercurial read paths outside the checkout. This module is loaded by
Mercurial, see ``HgRepository._cmd_options``; Weblate does not import it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mercurial import dirstate, extensions

if TYPE_CHECKING:
    from collections.abc import Callable

    from mercurial.ui import ui as hgui


def _ignorefiles(
    orig: Callable[[dirstate.dirstate], list[bytes]], self: dirstate.dirstate
) -> list[bytes]:
    """Return ignore files from the configuration only."""
    tracked = self._join(b".hgignore")
    return [filename for filename in orig(self) if filename != tracked]


def uisetup(ui: hgui) -> None:
    extensions.wrapfunction(dirstate.dirstate, "_ignorefiles", _ignorefiles)
