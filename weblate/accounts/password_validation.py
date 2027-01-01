# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX, check_password
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, ngettext

from weblate.accounts.models import AuditLog

if TYPE_CHECKING:
    from weblate.auth.models import User

MAX_RECENT_PASSWORD_HASHES = 16


class CharsPasswordValidator:
    """Validate whether the password is not only whitespace or single char."""

    def validate(self, password: str, user: User | None = None) -> None:
        if not password:
            return

        if not password.strip():
            raise ValidationError(
                gettext("This password consists of only whitespace."),
                code="password_whitespace",
            )
        if not password.strip(password[0]):
            raise ValidationError(
                gettext("This password is only a single character."),
                code="password_same_chars",
            )

    def get_help_text(self) -> str:
        return gettext(
            "Your password can't consist of a single character or only whitespace."
        )


class MaximalLengthValidator:
    """Validate that the password is of a maximal length."""

    def validate(self, password: str, user: User | None = None) -> None:
        if len(password) > settings.MAXIMAL_PASSWORD_LENGTH:
            raise ValidationError(
                ngettext(
                    "This password is too long. It must contain at most "
                    "%(max_length)d character.",
                    "This password is too long. It must contain at most "
                    "%(max_length)d characters.",
                    settings.MAXIMAL_PASSWORD_LENGTH,
                ),
                code="password_too_long",
                params={"max_length": settings.MAXIMAL_PASSWORD_LENGTH},
            )

    def get_help_text(self) -> str:
        return ngettext(
            "Your password must contain at most %(max_length)d character.",
            "Your password must contain at most %(max_length)d characters.",
            settings.MAXIMAL_PASSWORD_LENGTH,
        ) % {"max_length": settings.MAXIMAL_PASSWORD_LENGTH}


class PastPasswordsValidator:
    """Reject passwords that match the recent password history."""

    def validate(self, password: str, user: User | None = None) -> None:
        if user is None:
            return

        passwords = [user.password] if user.has_usable_password() else []
        if user.pk:
            passwords.extend(
                AuditLog.objects.get_past_passwords(user=user)
                .filter(params__has_key="password")
                .exclude(params__password__startswith=UNUSABLE_PASSWORD_PREFIX)
                .order_by("-timestamp", "-pk")
                .values_list("params__password", flat=True)[:MAX_RECENT_PASSWORD_HASHES]
            )

        if any(check_password(password, old) for old in passwords):
            raise ValidationError(
                gettext("Can not reuse previously used password."),
                code="password-past",
            )

    def get_help_text(self) -> str:
        return gettext("Your password can't match one of your recent passwords.")
