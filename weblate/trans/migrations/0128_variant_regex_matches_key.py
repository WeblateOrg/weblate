# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import regex
from django.db import migrations, models

from weblate.utils.regex import REGEX_TIMEOUT, compile_regex

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


LOGGER = logging.getLogger(__name__)
MAX_REPORTED_SKIPS = 20


def mark_matching_variant_keys(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    Variant = apps.get_model("trans", "Variant")
    database_alias = schema_editor.connection.alias
    pending = []
    skipped_count = 0
    skipped_ids: list[int] = []
    variants = (
        Variant.objects.using(database_alias)
        .exclude(variant_regex="")
        .only("id", "key", "variant_regex")
    )
    for variant in variants.iterator(chunk_size=1000):
        try:
            matches_key = compile_regex(variant.variant_regex).search(
                variant.key, timeout=REGEX_TIMEOUT
            )
        except (regex.error, TimeoutError):
            skipped_count += 1
            if len(skipped_ids) < MAX_REPORTED_SKIPS:
                skipped_ids.append(variant.pk)
            continue
        if matches_key is None:
            continue
        variant.regex_matches_key = True
        pending.append(variant)
        if len(pending) == 1000:
            Variant.objects.using(database_alias).bulk_update(
                pending, ("regex_matches_key",), batch_size=1000
            )
            pending.clear()
    if pending:
        Variant.objects.using(database_alias).bulk_update(
            pending, ("regex_matches_key",), batch_size=1000
        )
    if skipped_count:
        LOGGER.warning(
            "Could not backfill regex key matches for %d variants (first IDs: %s)",
            skipped_count,
            skipped_ids,
        )


class Migration(migrations.Migration):
    dependencies = [("trans", "0127_sanitize_cdn_addon_alert_urls")]

    operations = [
        migrations.AddField(
            model_name="variant",
            name="regex_matches_key",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(mark_matching_variant_keys, migrations.RunPython.noop),
    ]
