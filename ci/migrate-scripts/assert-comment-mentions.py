# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from weblate.auth.models import User
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Change, Comment

target = User.objects.get(username="Mentioned")
expected = {"mentioned": target.pk}
comment = Comment.objects.get(comment="@MENTIONED @mentioned @unknown")
assert comment.mentions == expected
assert Comment.objects.get(comment="@unknown").mentions == {}
assert (
    Change.objects.get(comment=comment, action=ActionEvents.COMMENT).mentions
    == expected
)
for action in (ActionEvents.COMMENT, ActionEvents.COMMENT_DELETE):
    change = Change.objects.get(action=action, details__comment="Deleted @Mentioned")
    assert change.comment_id is None
    assert change.mentions == expected
