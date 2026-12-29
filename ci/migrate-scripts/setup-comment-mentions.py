# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from weblate.auth.models import User
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Comment, Component

actor = User.objects.create_user("mention-author", "mention-author@example.org")
User.objects.create_user("Mentioned", "mentioned@example.org")
unit = Component.objects.get(slug="test").source_translation.unit_set.get(
    source="Hello, world!\n"
)
for text in ("@MENTIONED @mentioned @unknown", "@unknown", "Deleted @Mentioned"):
    comment = Comment.objects.create(unit=unit, user=actor, comment=text)
    unit.change_set.create(
        action=ActionEvents.COMMENT,
        comment=comment,
        user=actor,
        author=actor,
        details={"comment": text},
    )
    if text.startswith("Deleted"):
        comment.delete(user=actor)
