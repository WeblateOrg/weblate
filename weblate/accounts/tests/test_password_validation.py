# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Password validation tests."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from weblate.accounts.models import AuditLog
from weblate.accounts.password_validation import (
    MAX_RECENT_PASSWORD_HASHES,
    CharsPasswordValidator,
    PastPasswordsValidator,
)
from weblate.auth.models import User


class ValidationTest(SimpleTestCase):
    def validate(self, password: str) -> None:
        validator = CharsPasswordValidator()
        return validator.validate(password)

    def test_chars_good(self) -> None:
        self.validate("123")

    def test_chars_whitespace(self) -> None:
        with self.assertRaises(ValidationError):
            self.validate(" \r\n\t")

    def test_chars_same(self) -> None:
        with self.assertRaises(ValidationError):
            self.validate("x" * 10)


class PasswordHistoryTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            "history-test", "history@example.org", "current-secret"
        )

    def add_history(self, passwords: list[str]) -> list[AuditLog]:
        return AuditLog.objects.bulk_create(
            AuditLog(
                user=self.user,
                activity="password",
                params={"password": make_password(password)},
            )
            for password in passwords
        )

    def test_limit_caps_comparisons_and_allows_new_password(self) -> None:
        logs = self.add_history(
            [f"old-{index}" for index in range(MAX_RECENT_PASSWORD_HASHES + 1)]
        )
        AuditLog.objects.filter(pk__in=[log.pk for log in logs]).update(
            timestamp=timezone.now()
        )
        with patch(
            "weblate.accounts.password_validation.check_password",
            wraps=check_password,
        ) as checked:
            PastPasswordsValidator().validate("new-secret", self.user)

        self.assertEqual(
            [call.args[1] for call in checked.call_args_list],
            [
                self.user.password,
                *(log.params["password"] for log in reversed(logs[1:])),
            ],
        )
        with self.assertRaises(ValidationError) as caught:
            PastPasswordsValidator().validate("current-secret", self.user)
        self.assertEqual(caught.exception.code, "password-past")
        with self.assertRaises(ValidationError) as caught:
            PastPasswordsValidator().validate("old-1", self.user)
        self.assertEqual(caught.exception.code, "password-past")
        PastPasswordsValidator().validate("old-0", self.user)

        self.user.set_unusable_password()
        with self.assertRaises(ValidationError) as caught:
            PastPasswordsValidator().validate("old-1", self.user)
        self.assertEqual(caught.exception.code, "password-past")
        PastPasswordsValidator().validate("old-0", self.user)

    def test_ignores_expired_passwords(self) -> None:
        _, expired = self.add_history(["reused-secret", "expired-secret"])
        AuditLog.objects.filter(pk=expired.pk).update(
            timestamp=timezone.now() - timedelta(days=181)
        )

        with self.assertRaises(ValidationError) as caught:
            PastPasswordsValidator().validate("reused-secret", self.user)
        self.assertEqual(caught.exception.code, "password-past")
        PastPasswordsValidator().validate("expired-secret", self.user)

    def test_ignores_audit_entries_without_usable_passwords(self) -> None:
        self.add_history(["reused-secret"])
        AuditLog.objects.bulk_create(
            [
                *(
                    AuditLog(
                        user=self.user,
                        activity="reset",
                        params={},
                    )
                    for _ in range(MAX_RECENT_PASSWORD_HASHES + 1)
                ),
                *(
                    AuditLog(
                        user=self.user,
                        activity="password",
                        params={"password": make_password(None)},
                    )
                    for _ in range(MAX_RECENT_PASSWORD_HASHES + 1)
                ),
            ]
        )

        with self.assertRaises(ValidationError) as caught:
            PastPasswordsValidator().validate("reused-secret", self.user)
        self.assertEqual(caught.exception.code, "password-past")
        PastPasswordsValidator().validate("new-secret", self.user)
