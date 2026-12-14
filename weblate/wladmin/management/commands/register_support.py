# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import httpx2
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction

from weblate.utils.management.base import BaseCommand
from weblate.wladmin.forms import ActivateForm
from weblate.wladmin.models import SupportStatus

if TYPE_CHECKING:
    from django.core.management.base import CommandParser


STDIN = "-"


class Command(BaseCommand):
    help = "register a Weblate support package"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("token", help="activation token or - to read it from stdin")
        parser.add_argument(
            "--enable-backup",
            action="store_true",
            help="enable a newly created backup service",
        )

    @transaction.atomic
    def handle(self, *args: object, **options: object) -> None:
        token = sys.stdin.readline() if options["token"] == STDIN else options["token"]
        enable_backup = bool(options["enable_backup"])
        form = ActivateForm({"secret": token})
        if not form.is_valid():
            msg = "Invalid activation token."
            raise CommandError(msg)

        support = SupportStatus.objects.get_current(for_update=True)
        if support.secret != form.cleaned_data["secret"]:
            support = SupportStatus(**form.cleaned_data)
        try:
            service = support.refresh(enable_backup=enable_backup)
        except httpx2.HTTPStatusError as error:
            msg = "Could not register the support package."
            if error.response.status_code == 404:
                msg = "Invalid activation token."
            raise CommandError(msg) from None
        except (httpx2.HTTPError, KeyError, TypeError, ValueError, ValidationError):
            msg = "Could not register the support package."
            raise CommandError(msg) from None
        support.save_registration()
        self.stdout.write("Support package registered.")
        if service is not None:
            state = "enabled" if service.enabled else "disabled"
            self.stdout.write(f"Backup service {service.pk} is {state}.")
        elif enable_backup:
            self.stdout.write("No backup repository was provided.")
