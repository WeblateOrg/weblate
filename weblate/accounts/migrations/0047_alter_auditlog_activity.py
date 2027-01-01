# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0046_legacysession_usersession"),
    ]

    operations = [
        migrations.AlterField(
            model_name="auditlog",
            name="activity",
            field=models.CharField(
                choices=[
                    ("accepted", "accepted"),
                    ("admin-locked", "admin-locked"),
                    ("auth-connect", "auth-connect"),
                    ("auth-disconnect", "auth-disconnect"),
                    ("autocreated", "autocreated"),
                    ("blocked", "blocked"),
                    ("connect", "connect"),
                    ("disabled", "disabled"),
                    ("disabled-expiry", "disabled-expiry"),
                    ("donate", "donate"),
                    ("email", "email"),
                    ("email-cleanup", "email-cleanup"),
                    ("enabled", "enabled"),
                    ("external-create", "external-create"),
                    ("failed-auth", "failed-auth"),
                    ("full_name", "full_name"),
                    ("invited", "invited"),
                    ("locked", "locked"),
                    ("login", "login"),
                    ("login-new", "login-new"),
                    ("password", "password"),
                    ("password-leak", "password-leak"),
                    ("rate-limit", "rate-limit"),
                    ("recovery-generate", "recovery-generate"),
                    ("recovery-show", "recovery-show"),
                    ("register", "register"),
                    ("removal-request", "removal-request"),
                    ("removed", "removed"),
                    ("reset", "reset"),
                    ("reset-request", "reset-request"),
                    ("sent-email", "sent-email"),
                    ("session-end", "session-end"),
                    ("sessions-end", "sessions-end"),
                    ("sitewide-team-add", "sitewide-team-add"),
                    ("sitewide-team-change", "sitewide-team-change"),
                    ("sitewide-team-remove", "sitewide-team-remove"),
                    ("superuser-granted", "superuser-granted"),
                    ("superuser-revoked", "superuser-revoked"),
                    ("team-add", "team-add"),
                    ("team-admin-added", "team-admin-added"),
                    ("team-admin-removed", "team-admin-removed"),
                    ("team-change", "team-change"),
                    ("team-remove", "team-remove"),
                    ("token-created", "token-created"),
                    ("token-removed", "token-removed"),
                    ("tos", "tos"),
                    ("trial", "trial"),
                    ("twofactor-add", "twofactor-add"),
                    ("twofactor-failed", "twofactor-failed"),
                    ("twofactor-login", "twofactor-login"),
                    ("twofactor-remove", "twofactor-remove"),
                    ("username", "username"),
                ],
                db_index=True,
                max_length=20,
            ),
        ),
    ]
