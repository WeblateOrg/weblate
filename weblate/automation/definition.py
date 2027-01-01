# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import ValidationError as SchemaValidationError
from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.tokens import (
    AliasToken,
    FlowMappingEndToken,
    FlowMappingStartToken,
    FlowSequenceEndToken,
    FlowSequenceStartToken,
    TagToken,
)

from weblate.automation.expressions import expressions
from weblate.automation.schema import (
    CANONICAL_CHANGE_ACTIONS,
    CHANGE_ACTIONS,
    CHANGE_ALIASES,
    SCHEMA,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jsonschema.protocols import Validator


MAX_LIST_ITEMS = max(100, len(CANONICAL_CHANGE_ACTIONS))
MAX_NESTING_DEPTH = 32


def one_of(
    validator: Validator,
    subschemas: list[dict[str, Any]],
    instance: Any,  # ruff: ignore[any-type]
    schema: dict[str, Any],
) -> Iterator[SchemaValidationError]:
    """Check alternatives without retaining error trees for every mismatch."""
    matches = sum(
        validator.evolve(schema=subschema).is_valid(instance)
        for subschema in subschemas
    )
    if matches == 0:
        yield SchemaValidationError(
            f"{instance!r} is not valid under any of the given schemas"
        )
    elif matches > 1:
        yield SchemaValidationError(
            f"{instance!r} is valid under more than one of the given schemas"
        )


WorkflowValidator = validators.extend(Draft202012Validator, {"oneOf": one_of})


def walk(
    value: object, path: str = "workflow", depth: int = 0
) -> Iterator[tuple[str, dict[str, Any]]]:
    if depth > MAX_NESTING_DEPTH:
        raise ValidationError(gettext("Automation nesting is too deep."))
    if isinstance(value, dict):
        yield path, value
        for key, item in value.items():
            yield from walk(item, f"{path}.{key}", depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_LIST_ITEMS:
            raise ValidationError(
                gettext("%(path)s: Lists cannot exceed %(count)d items.")
                % {"path": path, "count": MAX_LIST_ITEMS}
            )
        for index, item in enumerate(value):
            yield from walk(item, f"{path}[{index}]", depth + 1)


def validate_workflow_size(value: object) -> None:
    """Apply the execution limit to the serialized, normalized definition."""
    if len(json.dumps(value, allow_nan=False).encode()) > 65536:
        raise ValidationError(gettext("Automation definitions cannot exceed 64 KiB."))


def normalize_change_events(value: object, path: str = "workflow") -> object:
    """Normalize public identifiers and legacy aliases without mutating input."""
    if isinstance(value, list):
        return [
            normalize_change_events(item, f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    if not isinstance(value, dict):
        return value
    result = {
        key: normalize_change_events(item, f"{path}.{key}")
        for key, item in value.items()
    }

    def event_name(name: object, event_path: str) -> object:
        if not isinstance(name, str):
            return name
        if name not in CHANGE_ACTIONS:
            raise ValidationError(
                gettext(
                    "%(path)s: Unknown change event “%(event)s”. Valid events: %(choices)s"
                )
                % {
                    "path": event_path,
                    "event": name,
                    "choices": ", ".join(CANONICAL_CHANGE_ACTIONS),
                }
            )
        return CHANGE_ALIASES.get(name, name)

    events = result.get("events")
    if result.get("trigger") == "change" and isinstance(events, list):
        result["events"] = [
            event_name(name, f"{path}.events[{index}]")
            for index, name in enumerate(events)
        ]
    if result.get("condition") == "change_action" and "value" in result:
        result["value"] = event_name(result["value"], f"{path}.value")
    return result


def validate_yaml_tokens(yaml: YAML, text: str) -> None:
    """Reject unsafe tokens and excessive flow nesting before loading YAML."""
    flow_depth = 0
    for token in yaml.scan(text):
        if isinstance(token, (AliasToken, TagToken)):
            raise ValidationError(gettext("YAML aliases and tags are not supported."))
        if isinstance(token, (FlowMappingStartToken, FlowSequenceStartToken)):
            flow_depth += 1
            if flow_depth > MAX_NESTING_DEPTH:
                raise ValidationError(gettext("Automation nesting is too deep."))
        elif isinstance(token, (FlowMappingEndToken, FlowSequenceEndToken)):
            flow_depth = max(0, flow_depth - 1)


def parse_workflow(value: object) -> dict[str, Any]:
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        text = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
        if len(text.encode()) > 65536:
            raise ValidationError(
                gettext("Automation definitions cannot exceed 64 KiB.")
            )
        yaml = YAML(typ="safe", pure=True)
        validate_yaml_tokens(yaml, text)
        result = yaml.load(text)
        # Enforce JSON types, reject timestamps, recursive input and non-string keys.
        if any(not isinstance(key, str) for _, node in walk(result) for key in node):
            raise ValidationError(gettext("Automation keys must be strings."))
        validate_workflow_size(result)
    except (YAMLError, ValueError, TypeError, RecursionError) as error:
        raise ValidationError(gettext("Invalid automation YAML or JSON.")) from error
    result = cast("dict[str, Any]", normalize_change_events(result))
    validate_workflow_size(result)
    validation_error = next(WorkflowValidator(SCHEMA).iter_errors(result), None)
    if validation_error is not None:
        path = (
            ".".join(str(part) for part in validation_error.absolute_path) or "workflow"
        )
        raise ValidationError(
            gettext("%(path)s: %(error)s")
            % {"path": path, "error": validation_error.message[:1024]}
        )
    # Schema validation rejects unknown keys before paths containing them are retained.
    nodes = list(walk(result))
    count = sum(
        "condition" in node
        or any(key in node for key in ("action", "choose", "sequence"))
        for _, node in nodes
    )
    if count > 100 or any(
        path.count(".sequence")
        + path.count(".conditions")
        + path.count(".default")
        + path.count(".choose")
        > 8
        for path, _ in nodes
    ):
        raise ValidationError(
            gettext("Automation exceeds 100 nodes or eight nesting levels.")
        )
    ids = [node["id"] for _, node in nodes if "action" in node and "id" in node]
    if len(ids) != len(set(ids)):
        raise ValidationError(gettext("Automation action IDs must be unique."))
    seen_ids: set[str] = set()
    for path, node in nodes:
        if "action" not in node:
            continue
        scope = node.get("scope", "component")
        if scope == "trigger" and (
            not result["triggers"]
            or any(trigger["trigger"] != "change" for trigger in result["triggers"])
        ):
            raise ValidationError(
                gettext("%(path)s: trigger scope requires only change triggers.")
                % {"path": path}
            )
        if scope.startswith("result:") and scope[7:] not in seen_ids:
            raise ValidationError(
                gettext("%(path)s: result scope requires an earlier action ID.")
                % {"path": path}
            )
        if "id" in node:
            seen_ids.add(node["id"])
    for path, node in nodes:
        if node.get("condition") == "not" and len(node["conditions"]) != 1:
            raise ValidationError(
                gettext("%(path)s: not requires exactly one condition.")
                % {"path": path}
            )
    expressions(
        [node["value"] for _, node in nodes if node.get("condition") == "expression"]
    )
    return result
