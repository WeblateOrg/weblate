# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import contextlib
import os
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from itertools import chain, combinations, islice
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, NotRequired, Required, TypedDict, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import Error as DjangoDatabaseError
from django.db import IntegrityError, transaction
from django.template import TemplateSyntaxError
from django.utils.functional import cached_property
from django.utils.text import slugify
from django.utils.translation import gettext
from translation_finder import discover

from weblate.formats.models import FILE_FORMATS
from weblate.logger import LOGGER
from weblate.trans.component_copy import (
    get_inherited_component_fields,
    should_copy_component_field,
)
from weblate.trans.defines import CATEGORY_DEPTH, COMPONENT_NAME_LENGTH
from weblate.trans.inherited_settings import apply_create_inheritance_defaults
from weblate.trans.models import Category, Component, Project
from weblate.trans.models import Category, Component
from weblate.trans.tasks import create_component
from weblate.trans.util import path_separator
from weblate.utils.change_origin import acting_user_context, capture_change_origin
from weblate.utils.errors import report_error
from weblate.utils.files import (
    is_managed_vcs_metadata_path,
    is_path_within_resolved_directory,
    remove_tree,
)
from weblate.utils.regex import (
    DEFAULT_LANGUAGE_REGEX,
    REGEX_TIMEOUT,
    compile_generated_regex,
    compile_regex,
    regex_match,
)
from weblate.utils.regex_worker import TEMPLATE_LIMIT
from weblate.utils.render import render_template
from weblate.utils.validators import validate_re

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from typing import Self, Unpack

    from translation_finder import DiscoveryResult

    from weblate.auth.models import User
    from weblate.formats.base import TranslationFormat

COPY_ATTRIBUTES = get_inherited_component_fields("project", "category_id")
DISCOVERY_PRESET_COMPONENT_MARKER = "__COMPONENT__"
DISCOVERY_PRESET_COMPONENT_TEMPLATE = "{{ component }}"
DISCOVERY_PRESET_LANGUAGE_CAPTURE = r"(?P<language>[^/.]*)"
DISCOVERY_PRESET_COMPONENT_CAPTURE = r"(?P<component>[^/]*)"
MAX_DISCOVERY_EXCLUSIONS = 32
MAX_DISCOVERY_PATHS = 100_000
MAX_DISCOVERY_COMPARISONS = 1_000_000
MAX_DISCOVERY_MATCH_SECONDS = 15
MAX_PRESET_RESULTS = 4096
MAX_PRESET_MASK_LENGTH = 512
MAX_PRESET_SEGMENTS = 16
MAX_PRESET_GROUP_SIZE = 128
MAX_PRESET_COMPARISONS = 8192
MAX_DETECTED_PRESETS = 50
MAX_PRESET_EXAMPLES = 8
MAX_PRESET_EXCLUSIONS = 8
PRESET_FILE_SUFFIX = re.compile(r"[a-zA-Z0-9._*-]*")
PRESET_PATH_SEGMENT = r"[^/*?\[\]]+"

type DiscoveryResultKey = tuple[str, str, str, str, str, str]
# Existing category pk, project root, or a preview-only virtual category path.
type CategoryLevelKey = int | tuple[int | None, tuple[str, ...]] | None


def normalize_category_path(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    return tuple(part.strip() for part in raw.split("/") if part.strip())


def validate_discovery_exclusions(value: str) -> None:
    patterns = [
        (i, line) for i, line in enumerate(value.splitlines(), 1) if line.strip()
    ]
    if len(patterns) > MAX_DISCOVERY_EXCLUSIONS:
        raise ValidationError(
            gettext("Enter at most %d exclusion expressions.")
            % MAX_DISCOVERY_EXCLUSIONS
        )
    for number, pattern in patterns:
        try:
            validate_re(pattern)
        except ValidationError as error:
            raise ValidationError(
                gettext("Line %(line)d: %(error)s")
                % {"line": number, "error": error.messages[0]}
            ) from error


class DiscoveryErrorMatch(TypedDict):
    name: str
    slug: str
    base_file: str
    mask: str
    files_langs: tuple[tuple[str, str], ...]


class DiscoveryKwargs(TypedDict):
    exclude: NotRequired[str]
    include: NotRequired[str]
    discovery_method: NotRequired[str]
    match: NotRequired[str]
    name_template: Required[str]
    language_regex: NotRequired[str]
    base_file_template: NotRequired[str]
    new_base_template: NotRequired[str]
    intermediate_template: NotRequired[str]
    filemask_template: NotRequired[str]
    file_format: Required[str]
    copy_addons: NotRequired[bool]


class MutableDiscoveryMatch(TypedDict):
    candidate_path: NotRequired[str]
    language_regex: NotRequired[str]
    files: set[str]
    languages: set[str]
    files_langs: set[tuple[str, str]]
    base_file: str
    new_base: str
    intermediate: str
    mask: str
    name: str
    slug: str
    category_path: tuple[str, ...]


class DiscoveryMatch(TypedDict):
    candidate_path: NotRequired[str]
    language_regex: NotRequired[str]
    files: set[str]
    languages: set[str]
    files_langs: tuple[tuple[str, str], ...]
    base_file: str
    new_base: str
    intermediate: str
    mask: str
    name: str
    slug: str
    category_path: tuple[str, ...]


class DetectedDiscoveryPresetValues(TypedDict):
    discovery_method: NotRequired[str]
    include: NotRequired[str]
    exclude: NotRequired[str]
    match: str
    file_format: str
    name_template: str
    base_file_template: str
    new_base_template: str
    intermediate_template: str
    language_regex: str
    filemask_template: str


class DetectedDiscoveryPreset(TypedDict):
    examples: tuple[str, ...]
    values: DetectedDiscoveryPresetValues
    source_count: NotRequired[int]
    reusable: NotRequired[bool]


@dataclass
class DetectedDiscoveryPresets:
    presets: list[DetectedDiscoveryPreset] = field(default_factory=list)
    truncated: bool = False
    format_results: list[DiscoveryResult] | None = None


def get_detected_discovery_preset_values_key(
    values: DetectedDiscoveryPresetValues,
) -> tuple[str, ...]:
    return (
        values.get("discovery_method", "regex"),
        values.get("include", ""),
        values.get("exclude", ""),
        values["match"],
        values["file_format"],
        values["name_template"],
        values["base_file_template"],
        values["new_base_template"],
        values["intermediate_template"],
        values["language_regex"],
        values["filemask_template"],
    )


def get_discovery_result_key(result: DiscoveryResult) -> DiscoveryResultKey:
    return (
        str(result.get("file_format", "")),
        str(result.get("filemask", "")),
        str(result.get("template", "")),
        str(result.get("new_base", "")),
        str(result.get("intermediate", "")),
        get_discovery_language_regex(result),
    )


def get_discovery_language_regex(result: DiscoveryResult) -> str:
    return str(result.get("language_regex") or DEFAULT_LANGUAGE_REGEX)


def split_discovery_path(value: str) -> list[str]:
    return value.split("/") if value else []


def common_string_prefix(values: list[str]) -> str:
    shortest = min(len(value) for value in values)
    result: list[str] = []
    for offset in range(shortest):
        char = values[0][offset]
        if any(value[offset] != char for value in values[1:]):
            break
        result.append(char)
    return "".join(result)


def common_string_suffix(values: list[str], prefix_length: int) -> str:
    smallest = min(len(value) for value in values)
    result: list[str] = []
    while prefix_length + len(result) < smallest:
        offset = len(result) + 1
        char = values[0][-offset]
        if any(value[-offset] != char for value in values[1:]):
            break
        result.append(char)
    result.reverse()
    return "".join(result)


def trim_common_prefix_to_separator(prefix: str) -> str:
    while prefix and prefix[-1].isalnum():
        prefix = prefix[:-1]
    return prefix


def trim_common_suffix_to_separator(suffix: str) -> str:
    while suffix and suffix[0].isalnum():
        suffix = suffix[1:]
    return suffix


def extract_component_variants(
    values: list[str],
    prefix: str,
    suffix: str,
) -> tuple[str, ...] | None:
    prefix_length = len(prefix)
    suffix_length = len(suffix)
    components: list[str] = []

    for value in values:
        end = len(value) - suffix_length if suffix_length else len(value)
        component = value[prefix_length:end]
        if not component or "*" in component:
            return None
        components.append(component)

    return tuple(components)


def generalize_component_segment(
    values: list[str],
) -> tuple[str, tuple[str, ...]] | None:
    if len(set(values)) < 2:
        return None

    prefix = common_string_prefix(values)
    suffix = common_string_suffix(values, len(prefix))
    prefix = trim_common_prefix_to_separator(prefix)
    suffix = trim_common_suffix_to_separator(suffix)
    attempts = (
        (prefix, suffix),
        ("", suffix),
        (prefix, ""),
        ("", ""),
    )
    for candidate_prefix, candidate_suffix in attempts:
        components = extract_component_variants(
            values,
            candidate_prefix,
            candidate_suffix,
        )
        if components is not None:
            return (
                f"{candidate_prefix}{DISCOVERY_PRESET_COMPONENT_MARKER}{candidate_suffix}",
                components,
            )

    return None


def render_discovery_match_segment(segment: str) -> str:
    marker = "__WEBLATE_COMPONENT_MARKER__"
    escaped = re.escape(segment.replace(DISCOVERY_PRESET_COMPONENT_MARKER, marker))
    escaped = escaped.replace(r"\*", DISCOVERY_PRESET_LANGUAGE_CAPTURE)
    return escaped.replace(
        re.escape(marker),
        DISCOVERY_PRESET_COMPONENT_CAPTURE,
    )


def generalize_discovery_template_field(
    values: list[str],
    *,
    component_values: tuple[str, ...],
) -> str | None:
    if not any(values):
        return ""
    if any(not value for value in values):
        return None
    if len(set(values)) == 1:
        return values[0]

    segments = [split_discovery_path(value) for value in values]
    segment_count = len(segments[0])
    if any(len(current) != segment_count for current in segments[1:]):
        return None

    differing = [
        index
        for index, values_at_index in enumerate(zip(*segments, strict=False))
        if len(set(values_at_index)) > 1
    ]
    if len(differing) != 1:
        return None

    component_index = differing[0]
    generalized = generalize_component_segment(
        [current[component_index] for current in segments]
    )
    if generalized is None:
        return None

    template_segment, extracted_components = generalized
    if extracted_components != component_values:
        return None

    path = segments[0].copy()
    path[component_index] = template_segment.replace(
        DISCOVERY_PRESET_COMPONENT_MARKER,
        DISCOVERY_PRESET_COMPONENT_TEMPLATE,
    )
    return "/".join(path)


def detected_match_preserves_filemask_groups(
    filemasks: list[str],
    match: str,
    component_values: tuple[str, ...],
) -> bool:
    compiled = compile_generated_regex(f"^{match}$")
    for filemask, component_value in zip(filemasks, component_values, strict=True):
        detected = regex_match(compiled, filemask)
        if (
            detected is None
            or detected.group("language") != "*"
            or detected.group("component") != component_value
        ):
            return False
    return True


def build_detected_discovery_preset(
    first: DiscoveryResult,
    second: DiscoveryResult,
) -> DetectedDiscoveryPreset | None:
    if first.get("file_format") != second.get("file_format"):
        return None

    language_regex = get_discovery_language_regex(first)
    if language_regex != get_discovery_language_regex(second):
        return None

    filemasks = [str(first.get("filemask", "")), str(second.get("filemask", ""))]
    if any(not filemask or filemask.count("*") != 1 for filemask in filemasks):
        return None

    segments = [split_discovery_path(filemask) for filemask in filemasks]
    segment_count = len(segments[0])
    if any(len(current) != segment_count for current in segments[1:]):
        return None

    language_indexes = [
        next(index for index, segment in enumerate(current) if "*" in segment)
        for current in segments
    ]
    if language_indexes[0] != language_indexes[1]:
        return None

    differing = [
        index
        for index, values_at_index in enumerate(zip(*segments, strict=False))
        if len(set(values_at_index)) > 1
    ]
    if len(differing) != 1:
        return None

    component_index = differing[0]
    generalized = generalize_component_segment(
        [current[component_index] for current in segments]
    )
    if generalized is None:
        return None

    generalized_segment, component_values = generalized
    if component_index == language_indexes[0] and any(
        "." in component_value for component_value in component_values
    ):
        return None

    match_segments = segments[0].copy()
    match_segments[component_index] = generalized_segment
    match = "/".join(
        render_discovery_match_segment(segment) for segment in match_segments
    )
    if not detected_match_preserves_filemask_groups(
        filemasks,
        match,
        component_values,
    ):
        return None

    base_file_template = generalize_discovery_template_field(
        [str(first.get("template", "")), str(second.get("template", ""))],
        component_values=component_values,
    )
    if base_file_template is None:
        return None

    new_base_template = generalize_discovery_template_field(
        [str(first.get("new_base", "")), str(second.get("new_base", ""))],
        component_values=component_values,
    )
    if new_base_template is None:
        return None

    intermediate_template = generalize_discovery_template_field(
        [str(first.get("intermediate", "")), str(second.get("intermediate", ""))],
        component_values=component_values,
    )
    if intermediate_template is None:
        return None

    values: DetectedDiscoveryPresetValues = {
        "match": match,
        "file_format": str(first["file_format"]),
        "name_template": DISCOVERY_PRESET_COMPONENT_TEMPLATE,
        "language_regex": language_regex,
        "base_file_template": base_file_template,
        "new_base_template": new_base_template,
        "intermediate_template": intermediate_template,
        "filemask_template": "",
    }

    return {
        "examples": tuple(sorted({filemask for filemask in filemasks if filemask})),
        "values": values,
    }


def get_detected_discovery_presets_from_results(
    discovered: list[DiscoveryResult],
) -> list[DetectedDiscoveryPreset]:
    return detect_discovery_presets_from_results(discovered).presets


def evenly_spaced[PresetValue](
    values: list[PresetValue], limit: int
) -> list[PresetValue]:
    if len(values) <= limit:
        return values
    return [values[index * (len(values) - 1) // (limit - 1)] for index in range(limit)]


@dataclass(frozen=True)
class SourcePresetLayout:
    file_format: str
    language_regex: str
    mask_suffix: str
    base_suffix: str | None
    new_base_suffix: str | None
    intermediate_suffix: str | None

    @property
    def source_suffix(self) -> str:
        return (
            self.base_suffix
            if self.base_suffix is not None
            else self.new_base_suffix or ""
        )

    def build_preset(
        self,
        stems: list[str],
        *,
        match: str,
        stem_template: str,
        reusable: bool,
    ) -> DetectedDiscoveryPreset:
        return {
            "examples": tuple(
                f"{stem}{self.source_suffix}" for stem in stems[:MAX_PRESET_EXAMPLES]
            ),
            "source_count": len(stems),
            "reusable": reusable,
            "values": {
                "match": match,
                "file_format": self.file_format,
                "name_template": (
                    DISCOVERY_PRESET_COMPONENT_TEMPLATE
                    if reusable
                    else f'{{{{ component|slice:"-{COMPONENT_NAME_LENGTH}:" }}}}'
                ),
                "language_regex": self.language_regex,
                "base_file_template": (
                    stem_template + self.base_suffix
                    if self.base_suffix is not None
                    else ""
                ),
                "new_base_template": (
                    stem_template + self.new_base_suffix
                    if self.new_base_suffix is not None
                    else ""
                ),
                "intermediate_template": (
                    stem_template + self.intermediate_suffix
                    if self.intermediate_suffix is not None
                    else ""
                ),
                "filemask_template": stem_template + self.mask_suffix,
            },
        }


def split_source_preset_mask(mask: str) -> tuple[str, str] | None:
    if mask.count("*") != 1 or any(char in mask for char in "?[]"):
        return None
    prefix, _, suffix = mask.partition("*")
    stem = prefix[:-1] if prefix.endswith((".", "_", "-")) else prefix
    mask_suffix = mask[len(stem) :]
    if (
        not stem.rpartition("/")[2]
        or "/" in suffix
        or not PRESET_FILE_SUFFIX.fullmatch(mask_suffix)
    ):
        return None
    return stem, mask_suffix


def get_source_preset_layout(
    key: DiscoveryResultKey, stem: str, mask_suffix: str
) -> SourcePresetLayout | None:
    file_format, _, base, new_base, intermediate, language_regex = key
    if not (base or new_base) or file_format not in FILE_FORMATS:
        return None
    monolingual = FILE_FORMATS[file_format].monolingual
    if (monolingual is True and not base) or (monolingual is False and base):
        return None

    base_suffix = base.removeprefix(stem) if base else None
    new_base_suffix = new_base.removeprefix(stem) if new_base else None
    intermediate_suffix = intermediate.removeprefix(stem) if intermediate else None
    for path, suffix in (
        (base, base_suffix),
        (new_base, new_base_suffix),
        (intermediate, intermediate_suffix),
    ):
        if suffix is not None and (
            suffix == path
            or (suffix and suffix[0] not in "._-")
            or "*" in suffix
            or not PRESET_FILE_SUFFIX.fullmatch(suffix)
        ):
            return None
    return SourcePresetLayout(
        file_format,
        language_regex,
        mask_suffix,
        base_suffix,
        new_base_suffix,
        intermediate_suffix,
    )


def iter_reusable_source_presets(
    layout: SourcePresetLayout,
    stems: list[str],
    covered: set[str],
    source_tails: Counter[tuple[str, ...]],
    repository: PresetPaths | None,
) -> Iterator[DetectedDiscoveryPreset]:
    by_tail: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for stem in stems:
        parts = tuple(stem.split("/"))
        for index in range(1, len(parts) - 1):
            by_tail[parts[index:]].append(stem)

    for tail, members in sorted(
        by_tail.items(), key=lambda item: (-len(item[0]), -len(item[1]), item[0])
    ):
        source_tail = (*tail[:-1], tail[-1] + layout.source_suffix)
        if source_tails[source_tail] != len(members):
            continue
        if len({stem.count("/") for stem in members}) < 2 or not covered.isdisjoint(
            members
        ):
            continue
        literal_tail = "/" + "/".join(tail)
        heads = [stem.removesuffix(literal_tail) for stem in members]
        prefix = common_string_prefix(heads).rpartition("/")[0]
        prefix = f"{prefix}/" if prefix else ""
        escaped_tail = re.escape(literal_tail)
        match = (
            f"(?P<parent>{re.escape(prefix)}(?:{PRESET_PATH_SEGMENT}/)*)"
            f"(?P<component>{PRESET_PATH_SEGMENT})(?P<tail>{escaped_tail})"
            f"{re.escape(layout.source_suffix)}"
        )
        excluded: str | None = None
        if repository:
            paths = {stem + layout.source_suffix for stem in members}
            if (excluded := repository.exclusions(match, paths)) is None:
                continue
        covered.update(members)
        preset = layout.build_preset(
            members,
            match=match,
            stem_template="{{ parent }}{{ component }}{{ tail }}",
            reusable=True,
        )
        if excluded:
            preset["values"]["exclude"] = excluded
        yield preset


def iter_exact_source_presets(
    layout: SourcePresetLayout, stems: Iterable[str]
) -> Iterator[DetectedDiscoveryPreset]:
    ending = ")" + re.escape(layout.source_suffix)
    opening = "(?P<component>"
    # Leave room for the anchors added to generated and editable expressions.
    remaining = TEMPLATE_LIMIT - len(opening) - len(ending) - 2
    members: list[str] = []
    alternatives: list[str] = []
    length = 0
    for stem in stems:
        escaped = re.escape(stem)
        if alternatives and length + len(escaped) + 1 > remaining:
            yield layout.build_preset(
                members,
                match=opening + "|".join(alternatives) + ending,
                stem_template=DISCOVERY_PRESET_COMPONENT_TEMPLATE,
                reusable=False,
            )
            members, alternatives, length = [], [], 0
        members.append(stem)
        alternatives.append(escaped)
        length += len(escaped) + 1
    if alternatives:
        yield layout.build_preset(
            members,
            match=opening + "|".join(alternatives) + ending,
            stem_template=DISCOVERY_PRESET_COMPONENT_TEMPLATE,
            reusable=False,
        )


def iter_repository_paths(
    root: str, entries: Callable[[str], Iterator[os.DirEntry[str]]]
) -> Iterator[str]:
    """Yield relative repository paths found under the discovery root."""
    base = Path(root).resolve()
    directories = [root]
    while directories:
        directory = directories.pop()
        for entry in entries(directory):
            try:
                is_directory = entry.is_dir(follow_symlinks=True)
            except OSError:
                # Ignore entries which disappear or become inaccessible.
                continue
            if is_managed_vcs_metadata_path(entry.name):
                continue
            if not is_path_within_resolved_directory(entry.path, base):
                continue
            yield path_separator(os.path.relpath(entry.path, root))
            if is_directory:
                directories.append(entry.path)


@dataclass
class PresetPaths:
    root: str
    comparisons: int = 0
    truncated: bool = False

    @cached_property
    def paths(self) -> list[str]:
        entries = iter_repository_paths(
            self.root, ComponentDiscovery.iter_directory_entries
        )
        paths = list(islice(entries, MAX_DISCOVERY_PATHS + 1))
        if len(paths) > MAX_DISCOVERY_PATHS:
            self.truncated = True
            return []
        return paths

    def exclusions(self, match: str, expected: set[str]) -> str | None:
        self.comparisons += len(self.paths)
        if self.truncated or self.comparisons > MAX_DISCOVERY_COMPARISONS:
            self.truncated = True
            return None
        pattern = compile_generated_regex(f"^{match}$")
        missing = expected.copy()
        extra: list[str] = []
        for path in self.paths:
            try:
                matched = regex_match(pattern, path)
            except TimeoutError:
                self.truncated = True
                return None
            if not matched:
                continue
            if path in missing:
                missing.remove(path)
            elif len(extra) < MAX_PRESET_EXCLUSIONS and path.splitlines() == [path]:
                extra.append(re.escape(path))
            else:
                return None
        if missing or any(len(line) > TEMPLATE_LIMIT for line in extra):
            return None
        return "\n".join(sorted(extra))


def infer_source_layout(
    layout: SourcePresetLayout, stems: list[str], repository: PresetPaths
) -> DetectedDiscoveryPreset | None:
    """Find a common directory sequence between variable modules and packages."""
    directories = [stem.split("/")[:-1] for stem in stems]
    names = [stem.rpartition("/")[2] for stem in stems]
    prefix = common_string_prefix(names)
    suffix = common_string_suffix(names, len(prefix))
    if len(prefix) + len(suffix) < 3 or len(set(names)) == 1:
        return None
    # Prefer the longest literal directory sequence shared by all sources.
    first = min(directories, key=len)
    for length in range(len(first) - 1, 0, -1):
        for start in range(1, len(first) - length + 1):
            anchor = "/" + "/".join(first[start : start + length]) + "/"
            if all(anchor in stem for stem in stems):
                filename = re.escape(prefix) + r"[^/.*?\[\]]*" + re.escape(suffix)
                return build_nested_preset(layout, stems, repository, anchor, filename)
    return None


def build_nested_preset(
    layout: SourcePresetLayout,
    stems: list[str],
    repository: PresetPaths,
    anchor: str,
    filename: str,
) -> DetectedDiscoveryPreset | None:
    heads = [stem.partition(anchor)[0] for stem in stems]
    prefix = common_string_prefix(heads).rpartition("/")[0]
    prefix = re.escape(prefix + "/") if prefix else ""
    segment = PRESET_PATH_SEGMENT
    match = (
        f"(?P<component>{prefix}(?:{segment}/)*{segment}{re.escape(anchor)}"
        f"(?:{segment}/)*{filename}){re.escape(layout.source_suffix)}"
    )
    if len(match) + 2 > TEMPLATE_LIMIT:
        return None
    excluded = repository.exclusions(
        match, {stem + layout.source_suffix for stem in stems}
    )
    if excluded is None:
        return None
    preset = layout.build_preset(
        stems,
        match=match,
        stem_template=DISCOVERY_PRESET_COMPONENT_TEMPLATE,
        reusable=True,
    )
    preset["values"]["name_template"] = (
        f'{{{{ component|slice:"-{COMPONENT_NAME_LENGTH}:" }}}}'
    )
    if excluded:
        preset["values"]["exclude"] = excluded
    return preset


def detect_source_presets(
    keys: list[DiscoveryResultKey],
    *,
    complete: bool,
    repository: PresetPaths | None = None,
) -> tuple[list[DetectedDiscoveryPreset], set[DiscoveryResultKey], bool]:
    layouts: dict[SourcePresetLayout, dict[str, DiscoveryResultKey]] = defaultdict(dict)
    schemes: dict[str, set[SourcePresetLayout | None]] = defaultdict(set)
    source_counts = Counter(key[2] or key[3] for key in keys)
    mask_counts = Counter(key[1] for key in keys)
    source_tails: Counter[tuple[str, ...]] = Counter()
    for key in keys:
        mask, base, new_base = key[1:4]
        if complete:
            for source in {base, new_base} - {""}:
                source_parts = tuple(source.rsplit("/", MAX_PRESET_SEGMENTS))
                source_tails.update(
                    source_parts[index:] for index in range(1, len(source_parts) - 1)
                )
        if (parts := split_source_preset_mask(mask)) is None:
            continue
        stem, mask_suffix = parts
        layout = None
        if (
            source_counts[base or new_base] == 1
            and mask_counts[mask] == 1
            and all(len(path) <= MAX_PRESET_MASK_LENGTH for path in key[1:5])
            and mask.count("/") < MAX_PRESET_SEGMENTS
        ):
            layout = get_source_preset_layout(key, stem, mask_suffix)
        # A conflicting or unrecognized layout is still evidence about this scheme.
        schemes[mask_suffix].add(layout)
        if layout is not None:
            layouts[layout][stem] = key

    presets: list[DetectedDiscoveryPreset] = []
    used: set[DiscoveryResultKey] = set()
    for layout, results in sorted(layouts.items(), key=lambda item: -len(item[1])):
        if len(results) < 2:
            continue
        stems = list(results)
        if (
            complete
            and repository
            and (nested := infer_source_layout(layout, stems, repository))
        ):
            presets.append(nested)
            used.update(results.values())
            if len(presets) > MAX_DETECTED_PRESETS:
                return presets[:MAX_DETECTED_PRESETS], used, True
            continue
        covered: set[str] = set()
        reusable = (
            iter_reusable_source_presets(
                layout, stems, covered, source_tails, repository
            )
            if complete and len(schemes[layout.mask_suffix]) == 1
            else ()
        )
        exact = iter_exact_source_presets(
            layout, (stem for stem in stems if stem not in covered)
        )
        presets.extend(
            islice(chain(reusable, exact), MAX_DETECTED_PRESETS + 1 - len(presets))
        )
        if len(presets) > MAX_DETECTED_PRESETS:
            return presets[:MAX_DETECTED_PRESETS], used, True
        used.update(results.values())
    return presets, used, False


def iter_preset_group_pairs(
    results: list[tuple[str, DiscoveryResult]],
) -> Iterator[tuple[DiscoveryResult, DiscoveryResult]]:
    by_segment: dict[str, deque[DiscoveryResult]] = {}
    for segment, result in results:
        by_segment.setdefault(segment, deque()).append(result)
    if len(by_segment) < 2:
        return

    segments = evenly_spaced(sorted(by_segment), MAX_PRESET_GROUP_SIZE)
    selected: list[tuple[str, DiscoveryResult]] = []
    while segments and len(selected) < MAX_PRESET_GROUP_SIZE:
        remaining = []
        for segment in segments:
            if len(selected) >= MAX_PRESET_GROUP_SIZE:
                break
            selected.append((segment, by_segment[segment].popleft()))
            if by_segment[segment]:
                remaining.append(segment)
        segments = remaining

    for first, second in combinations(selected, 2):
        if first[0] != second[0]:
            yield first[1], second[1]


def get_preset_pair_groups(
    unique_results: dict[DiscoveryResultKey, DiscoveryResult],
) -> tuple[list[Iterator[tuple[DiscoveryResult, DiscoveryResult]]], bool]:
    truncated = False
    groups: dict[tuple[object, ...], list[tuple[str, DiscoveryResult]]] = {}
    for key, result in unique_results.items():
        filemask = key[1]
        if len(filemask) > MAX_PRESET_MASK_LENGTH or filemask.count("*") != 1:
            truncated |= len(filemask) > MAX_PRESET_MASK_LENGTH
            continue
        segments = split_discovery_path(filemask)
        if len(segments) > MAX_PRESET_SEGMENTS:
            truncated = True
            continue
        language_index = next(
            index for index, segment in enumerate(segments) if "*" in segment
        )
        for index, segment in enumerate(segments):
            group_key = (
                key[0],
                key[5],
                language_index,
                index,
                tuple(segments[:index]),
                tuple(segments[index + 1 :]),
            )
            groups.setdefault(group_key, []).append((segment, result))

    pair_groups: list[Iterator[tuple[DiscoveryResult, DiscoveryResult]]] = []
    for results in groups.values():
        if len({segment for segment, _ in results}) < 2:
            continue
        truncated |= len(results) > MAX_PRESET_GROUP_SIZE
        pair_groups.append(iter_preset_group_pairs(results))
    if len(pair_groups) > MAX_PRESET_COMPARISONS:
        truncated = True
        pair_groups = evenly_spaced(pair_groups, MAX_PRESET_COMPARISONS)
    return pair_groups, truncated


def detect_discovery_presets_from_results(
    discovered: list[DiscoveryResult],
    *,
    complete: bool = True,
    repository: PresetPaths | None = None,
) -> DetectedDiscoveryPresets:
    unique_results: dict[DiscoveryResultKey, DiscoveryResult] = {}
    for result in discovered:
        key = get_discovery_result_key(result)
        if key[0] and key[1]:
            unique_results.setdefault(key, result)

    keys = sorted(unique_results)
    sampled = len(keys) > MAX_PRESET_RESULTS
    keys = evenly_spaced(keys, MAX_PRESET_RESULTS)
    source_presets, used, source_truncated = detect_source_presets(
        keys, complete=complete and not sampled, repository=repository
    )
    pair_groups, pair_truncated = get_preset_pair_groups(
        {key: unique_results[key] for key in keys if key not in used}
    )
    truncated = (
        sampled
        or source_truncated
        or pair_truncated
        or bool(repository and repository.truncated)
    )

    candidates: dict[tuple[str, ...], dict[str, object]] = {}
    pending: deque[
        tuple[
            tuple[DiscoveryResult, DiscoveryResult],
            Iterator[tuple[DiscoveryResult, DiscoveryResult]],
        ]
    ] = deque()
    for group in pair_groups:
        try:
            pending.append((next(group), group))
        except StopIteration:
            continue
    comparisons = 0
    while pending and comparisons < MAX_PRESET_COMPARISONS:
        (first, second), group = pending.popleft()
        with contextlib.suppress(StopIteration):
            pending.append((next(group), group))
        comparisons += 1
        if detected := build_detected_discovery_preset(first, second):
            preset_key = get_detected_discovery_preset_values_key(detected["values"])
            if preset_key not in candidates:
                if len(source_presets) + len(candidates) >= MAX_DETECTED_PRESETS:
                    truncated = True
                    continue
                candidates[preset_key] = {
                    "examples": set(detected["examples"]),
                    "values": detected["values"],
                }
            else:
                examples = cast("set[str]", candidates[preset_key]["examples"])
                examples.update(detected["examples"])
                if len(examples) > MAX_PRESET_EXAMPLES:
                    candidates[preset_key]["examples"] = set(
                        sorted(examples)[:MAX_PRESET_EXAMPLES]
                    )
    if comparisons == MAX_PRESET_COMPARISONS and pending:
        truncated = True

    presets: list[DetectedDiscoveryPreset] = [
        {
            "examples": tuple(sorted(cast("set[str]", candidate["examples"]))),
            "values": cast("DetectedDiscoveryPresetValues", candidate["values"]),
        }
        for candidate in sorted(
            candidates.values(),
            key=lambda item: (
                min(cast("set[str]", item["examples"])),
                cast("DetectedDiscoveryPresetValues", item["values"])["match"],
            ),
        )
    ]
    return DetectedDiscoveryPresets(
        presets=[*source_presets, *presets], truncated=truncated
    )


def discovery_path(key: DiscoveryResultKey) -> str:
    return key[2] or key[3] or key[1]


def format_name_groups(paths: list[str]) -> Iterator[dict[str, str]]:
    """Use the shortest unique trailing path without the file extension."""
    parts = [Path(path).with_suffix("").parts for path in paths]
    counts = Counter(item[-size:] for item in parts for size in range(1, len(item) + 1))
    for path, item in zip(paths, parts, strict=True):
        filename = Path(path)
        for size in range(1, len(item) + 1):
            if counts[item[-size:]] == 1:
                break
        yield {
            "component": " – ".join(item[-size:]).replace("*", "").strip(" –_.-")
            or filename.parent.name,
            "filename": filename.name,
            "stem": filename.stem,
            "directory": filename.parent.name,
            "path": path,
        }


def format_presets(results: list[DiscoveryResult]) -> Iterator[DetectedDiscoveryPreset]:
    groups: dict[str, set[DiscoveryResultKey]] = defaultdict(set)
    for result in results:
        key = get_discovery_result_key(result)
        if key[0] in FILE_FORMATS and key[1]:
            groups[key[0]].add(key)
    for file_format, keys in sorted(
        groups.items(), key=lambda item: (-len(item[1]), item[0])
    ):
        if len(keys) < 2 or len({key[1] for key in keys}) != len(keys):
            continue
        yield {
            "examples": tuple(sorted(map(discovery_path, keys))[:MAX_PRESET_EXAMPLES]),
            "source_count": len(keys),
            "reusable": True,
            "values": {
                "discovery_method": "format",
                "match": "",
                "file_format": file_format,
                "name_template": DISCOVERY_PRESET_COMPONENT_TEMPLATE,
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "filemask_template": "",
                "language_regex": DEFAULT_LANGUAGE_REGEX,
            },
        }


def discover_component_preset_results(
    component: Component,
) -> tuple[list[DiscoveryResult], bool, bool]:
    discovered = discover(
        component.full_path,
        source_language=component.source_language.code,
    )
    truncated = discovered.truncated or bool(
        getattr(discovered, "sniff_limit_reasons", ())
    )
    eager = not discovered
    if eager:
        discovered = discover(
            component.full_path,
            source_language=component.source_language.code,
            eager=True,
            hint=component.filemask,
        )
        truncated |= discovered.truncated or bool(
            getattr(discovered, "sniff_limit_reasons", ())
        )
    return discovered, truncated, eager


def get_component_detected_discovery_presets(
    component: Component,
) -> DetectedDiscoveryPresets:
    try:
        discovered, truncated, eager = discover_component_preset_results(component)
        detected = detect_discovery_presets_from_results(
            discovered,
            complete=not truncated,
            repository=PresetPaths(component.full_path),
        )
    except Exception:  # pragma: no cover - defensive fallback
        report_error(
            "Component discovery preset detection failed",
            project=component.project,
        )
        return DetectedDiscoveryPresets()
    if not truncated and not eager and len(discovered) <= MAX_PRESET_RESULTS:
        detected.format_results = discovered
        detected.presets.sort(
            key=lambda item: (
                item.get("reusable") is False,
                bool(item["values"].get("exclude")),
            )
        )
        combined = [*format_presets(discovered), *detected.presets]
        detected.truncated |= len(combined) > MAX_DETECTED_PRESETS
        detected.presets = combined[:MAX_DETECTED_PRESETS]
    detected.truncated |= truncated
    return detected


class ComponentDiscovery:
    def __init__(
        self,
        component: Component | None,
        *,
        path: str | None = None,
        user: User | None = None,
        **configuration: Unpack[DiscoveryKwargs],
    ) -> None:
        self.component = component
        self.user = user
        self.path = path if path is not None else self._require_component().full_path
        self.configuration = configuration
        self.discovery_method = configuration.get("discovery_method", "regex")
        by_format = self.discovery_method == "format"
        exclude = configuration.get("exclude", "")
        include = configuration.get("include", "")
        validate_discovery_exclusions(exclude)
        self.exclusions = [
            compile_regex(line) for line in exclude.splitlines() if line.strip()
        ]
        self.inclusion = compile_regex(include) if include and by_format else None
        self.excluded: list[tuple[str, str]] = []
        self.filter_checks = 0
        self.format_results: list[DiscoveryResult] | None = None
        self.errors: list[tuple[DiscoveryErrorMatch, str]] = []
        self.limit_exceeded = False
        self._matching_deadline: float | None = None
        self.template_error = False
        self.scan_error = False
        self.match = "" if by_format else configuration["match"]
        self.path_match = self.compile_match(self.match)
        self.name_template = configuration["name_template"]
        self.base_file_template = (
            "" if by_format else configuration.get("base_file_template", "")
        )
        self.new_base_template = (
            "" if by_format else configuration.get("new_base_template", "")
        )
        self.intermediate_template = (
            "" if by_format else configuration.get("intermediate_template", "")
        )
        self.filemask_template = (
            "" if by_format else configuration.get("filemask_template", "")
        )
        self.language_re = (
            DEFAULT_LANGUAGE_REGEX
            if by_format
            else configuration.get("language_regex", DEFAULT_LANGUAGE_REGEX)
        )
        self.language_match = compile_regex(self.language_re)
        self.file_format = configuration["file_format"]
        self.copy_addons = configuration.get("copy_addons", True)
        self._category_chain_cache: dict[
            tuple[int | None, tuple[str, ...]], Category
        ] = {}
        self._category_validation_cache: dict[
            tuple[int | None, tuple[str, ...]], str | None
        ] = {}
        self._category_writes_deferred = False
        self.category_writes_scheduled = False

    @classmethod
    def for_repository_import(
        cls,
        *,
        path: str,
        user: User | None = None,
        **configuration: Unpack[DiscoveryKwargs],
    ) -> Self:
        """Create discovery for inspecting a repository before a component exists."""
        return cls(None, path=path, user=user, **configuration)

    def _require_component(self) -> Component:
        if self.component is None:
            msg = "Repository import discovery does not have a component"
            raise RuntimeError(msg)
        return self.component

    def with_component(self, component: Component) -> Self:
        """Return component discovery retaining repository inspection results."""
        if self.component is not None:
            msg = "Component discovery already has a component"
            raise RuntimeError(msg)
        discovery = type(self)(component, user=self.user, **self.configuration)
        discovery.excluded = self.excluded.copy()
        discovery.errors = self.errors.copy()
        discovery.limit_exceeded = self.limit_exceeded
        discovery.template_error = self.template_error
        discovery.scan_error = self.scan_error
        for name in (
            "repository_paths",
            "matches",
            "matched_files",
            "matched_components",
        ):
            if name in self.__dict__:
                discovery.__dict__[name] = self.__dict__[name]
        return discovery

    @property
    def create_from_template(self) -> bool:
        return self.filemask_template is not None and bool(
            str(self.filemask_template.strip())
        )

    def add_error(self, reason: str, *, mask: str = "") -> None:
        match: DiscoveryErrorMatch = {
            "name": gettext("Discovery configuration"),
            "slug": "",
            "base_file": "",
            "mask": mask,
            "files_langs": (),
        }
        error = (match, reason)
        if error not in self.errors:
            self.errors.append(error)

    @cached_property
    def file_format_cls(self) -> type[TranslationFormat]:
        return FILE_FORMATS[self.file_format]

    @staticmethod
    def extract_kwargs(params: Mapping[str, object]) -> DiscoveryKwargs:
        """Extract kwargs for discovery from wider dict."""
        kwargs: DiscoveryKwargs = {
            "match": cast("str", params.get("match", "")),
            "exclude": cast("str", params.get("exclude", "")),
            "include": cast("str", params.get("include", "")),
            "discovery_method": cast("str", params.get("discovery_method", "regex")),
            "name_template": cast("str", params["name_template"]),
            "file_format": cast("str", params["file_format"]),
        }
        if "language_regex" in params:
            kwargs["language_regex"] = cast("str", params["language_regex"])
        if "base_file_template" in params:
            kwargs["base_file_template"] = cast("str", params["base_file_template"])
        if "new_base_template" in params:
            kwargs["new_base_template"] = cast("str", params["new_base_template"])
        if "intermediate_template" in params:
            kwargs["intermediate_template"] = cast(
                "str", params["intermediate_template"]
            )
        if "filemask_template" in params:
            kwargs["filemask_template"] = cast("str", params["filemask_template"])
        if "copy_addons" in params:
            kwargs["copy_addons"] = cast("bool", params["copy_addons"])
        return kwargs

    def compile_match(self, match: str):
        parts = match.split("(?P=language)")
        offset = 1
        while len(parts) > 1:
            parts[0:2] = [f"{parts[0]}(?P<_language_{offset}>(?P=language)){parts[1]}"]
            offset += 1
        return compile_regex(f"^{parts[0]}$")

    def compile_mask_match(self, mask: str):
        """Compile a regex that extracts language codes from a file mask."""
        pattern = re.escape(mask).replace(r"\*", r"(?P<language>[^/]+)", 1)
        return compile_generated_regex(
            "^" + pattern.replace(r"\*", r"(?P=language)") + "$"
        )

    @staticmethod
    def mask_path_bounds(mask: str) -> tuple[str, ...] | None:
        """Return literal parts around wildcards."""
        if "*" not in mask:
            return None
        return tuple(mask.split("*"))

    @staticmethod
    def path_matches_mask_bounds(path: str, bounds: tuple[str, ...]) -> bool:
        """Return whether a path matches the literal parts around wildcards."""
        if not path.startswith(bounds[0]):
            return False

        pos = len(bounds[0])
        for index, part in enumerate(bounds[1:], start=1):
            is_last = index == len(bounds) - 1
            if is_last:
                if part:
                    if not path.endswith(part):
                        return False
                    # Each wildcard must match at least one character.
                    return len(path) - len(part) > pos
                return len(path) > pos

            # leave at least one character for the preceding wildcard.
            found = path.find(part, pos + 1)
            if found == -1:
                return False
            pos = found + len(part)

        return True

    def build_match_from_groups(
        self, groups: Mapping[str, str], *, mask: str, path: str | None = None
    ) -> MutableDiscoveryMatch:
        name = self.render_discovery_template("name_template", groups)
        files = {path} if path else set()
        languages: set[str] = set()
        files_langs: set[tuple[str, str]] = set()
        if path and groups.get("language"):
            languages.add(groups["language"])
            files_langs.add((path, groups["language"]))
        category_path: tuple[str, ...] = ()
        if "category" in self.path_match.groupindex:
            category_path = normalize_category_path(groups.get("category"))
        return {
            "files": files,
            "languages": languages,
            "files_langs": files_langs,
            "base_file": self.render_discovery_template("base_file_template", groups),
            "new_base": self.render_discovery_template("new_base_template", groups),
            "intermediate": self.render_discovery_template(
                "intermediate_template", groups
            ),
            "mask": mask,
            "name": name,
            "slug": slugify(name),
            "category_path": category_path,
        }

    def render_discovery_template(self, setting: str, groups: Mapping[str, str]) -> str:
        """Record invalid configuration without treating partial discovery as complete."""
        try:
            return render_template(getattr(self, setting), **groups)
        except TemplateSyntaxError as error:
            self.template_error = True
            self.add_error(
                gettext("Could not render %(setting)s template: %(error)s")
                % {"setting": setting, "error": error}
            )
            raise

    def _iter_repository_paths(self):
        return iter_repository_paths(self.path, self.iter_directory_entries)

    def _match_deadline_exceeded(self) -> bool:
        """Share one work budget across path matching, grouping, and mask scans."""
        now = monotonic()
        if self._matching_deadline is None:
            self._matching_deadline = now + MAX_DISCOVERY_MATCH_SECONDS
        if now < self._matching_deadline:
            return False
        if not self.limit_exceeded:
            self.add_error(
                gettext(
                    "Component discovery stopped because matching repository paths took too long."
                )
            )
        self.limit_exceeded = True
        return True

    @staticmethod
    def iter_directory_entries(directory: str):
        """Yield directory entries without materializing the directory listing."""
        try:
            with os.scandir(directory) as entries:
                yield from entries
        except OSError:
            # Match os.walk's default behavior for inaccessible directories.
            pass

    @cached_property
    def repository_paths(self) -> list[str]:
        """Return relative repository paths under the discovery root."""
        paths = list(islice(self._iter_repository_paths(), MAX_DISCOVERY_PATHS + 1))
        if len(paths) > MAX_DISCOVERY_PATHS:
            self.limit_exceeded = True
            self.add_error(
                gettext(
                    "Component discovery stopped because the repository contains too many paths."
                )
            )
            return []
        return paths

    def _match_language(
        self, language_part: str | None, language_regex: str | None = None
    ) -> bool:
        if language_part is None:
            return False
        try:
            return bool(
                regex_match(language_regex or self.language_match, language_part)
            )
        except TimeoutError:
            report_error(
                "Component discovery language regex timed out",
                project=self.component.project if self.component else None,
            )
            self.add_error(
                gettext(
                    "The language filter regular expression is too complex and took too long to evaluate."
                ),
                mask=self.language_re,
            )
            LOGGER.warning(
                "Regex matching timed out for discovery language: %s",
                language_part,
            )
            raise

    def _get_classic_match(self, path: str) -> tuple[str, dict[str, str], str] | None:
        """Return a classic translation-file match for a path."""
        try:
            matches = regex_match(self.path_match, path)
        except TimeoutError:
            report_error(
                "Component discovery path regex timed out",
                project=self.component.project if self.component else None,
            )
            self.add_error(
                gettext(
                    "The regular expression used to match discovered files is too complex and took too long to evaluate."
                ),
                mask=self.match,
            )
            LOGGER.warning("Regex matching timed out for discovery path: %s", path)
            raise

        if not matches:
            return None

        language_part = matches.group("language")
        if not self._match_language(language_part):
            return None

        replacements = [(matches.start("language"), matches.end("language"))]
        replacements.extend(
            (matches.start(group), matches.end(group))
            for group in matches.groupdict()
            if group.startswith("_language_")
        )
        maskparts = []
        maskpath = path
        for start, end in sorted(replacements, reverse=True):
            maskparts.append(maskpath[end:])
            maskpath = maskpath[:start]
        maskparts.append(maskpath)

        return path, matches.groupdict(), "*".join(reversed(maskparts))

    def _get_base_mode_match(self, path: str) -> tuple[str, dict[str, str], str] | None:
        """Return a base-mode match using the configured file mask template."""
        try:
            matches = regex_match(self.path_match, path)
        except TimeoutError:
            report_error(
                "Component discovery path regex timed out",
                project=self.component.project if self.component else None,
            )
            self.add_error(
                gettext(
                    "The regular expression used to match discovered files is too complex and took too long to evaluate."
                ),
                mask=self.match,
            )
            LOGGER.warning("Regex matching timed out for discovery path: %s", path)
            raise

        if not matches:
            return None

        groups = {
            key: value
            for key, value in matches.groupdict().items()
            if value is not None
        }
        if mask := self.render_discovery_template("filemask_template", groups):
            return path, groups, mask
        return None

    def _collect_translations_by_mask(  # ruff: ignore[complex-structure]
        self,
        masks: set[str],
        exclude_paths: dict[str, set[str]],
        language_filters: dict[str, str],
    ) -> dict[str, list[tuple[str, str]]]:
        """Return translation files for each mask in a single path scan."""
        if not masks:
            return {}

        masks_by_directory: dict[str, list[str]] = defaultdict(list)
        if all(
            mask.count("*") == 1 and "*" not in mask.rpartition("/")[0]
            for mask in masks
        ):
            for mask in masks:
                masks_by_directory[mask.rpartition("/")[0]].append(mask)
            comparisons = sum(
                len(masks_by_directory.get(path.rpartition("/")[0], ()))
                for path in self.repository_paths
            )
        else:
            comparisons = len(self.repository_paths) * len(masks)
        if comparisons > MAX_DISCOVERY_COMPARISONS:
            self.limit_exceeded = True
            self.add_error(
                gettext(
                    "Component discovery stopped because matching translation files would require too many comparisons."
                )
            )
            return {}

        compiled = {}
        for mask in masks:
            if self._match_deadline_exceeded():
                return {}
            compiled[mask] = self.compile_mask_match(mask)
        mask_depths = {mask: mask.count("/") for mask in masks}
        bounds = {
            mask: mask_bounds
            for mask in masks
            if (mask_bounds := self.mask_path_bounds(mask)) is not None
        }
        result: dict[str, list[tuple[str, str]]] = {mask: [] for mask in masks}

        for path in self.repository_paths:
            if self._match_deadline_exceeded():
                return {}
            path_depth = path.count("/")
            path_masks = (
                masks_by_directory.get(path.rpartition("/")[0], ())
                if masks_by_directory
                else compiled
            )
            for mask in path_masks:
                if self._match_deadline_exceeded():
                    return {}
                if path_depth != mask_depths[mask]:
                    continue
                if path in exclude_paths.get(mask, set()):
                    continue
                # to improve performance, skip paths that do not match the bounds around the wildcard
                if mask in bounds and not self.path_matches_mask_bounds(
                    path, bounds[mask]
                ):
                    continue
                try:
                    matches = regex_match(compiled[mask], path)
                except TimeoutError:
                    report_error(
                        "Component discovery mask regex timed out",
                        project=self.component.project if self.component else None,
                    )
                    self.add_error(
                        gettext(
                            "The file mask used for discovery is too complex and took too long to evaluate."
                        ),
                        mask=mask,
                    )
                    LOGGER.warning(
                        "Regex matching timed out for discovery file mask: %s", path
                    )
                    self.limit_exceeded = True
                    return {}
                if not matches:
                    continue
                language_part = matches.group("language")
                try:
                    if not self._match_language(
                        language_part, language_filters.get(mask)
                    ):
                        continue
                except TimeoutError:
                    self.limit_exceeded = True
                    return {}
                result[mask].append((path, language_part))
                # A path normally matches a single component mask.
                break
        return result

    def accepts_path(self, path: str) -> bool:
        if self._match_deadline_exceeded():
            return False
        self.filter_checks += len(self.exclusions) + int(self.inclusion is not None)
        if self.filter_checks > MAX_DISCOVERY_COMPARISONS:
            self.limit_exceeded = True
            self.add_error(
                gettext(
                    "Component discovery stopped after too many path filter comparisons."
                )
            )
            return False
        try:  # ruff: ignore[too-many-statements-in-try-clause]
            if self.inclusion:
                included = self.inclusion.fullmatch(path, timeout=REGEX_TIMEOUT)
                if self._match_deadline_exceeded() or not included:
                    return False
            for pattern in self.exclusions:
                if self._match_deadline_exceeded():
                    return False
                excluded = pattern.fullmatch(path, timeout=REGEX_TIMEOUT)
                if self._match_deadline_exceeded():
                    return False
                if excluded:
                    self.excluded.append((path, pattern.pattern))
                    return False
        except TimeoutError:
            self.limit_exceeded = True
            self.add_error(
                gettext("The discovery path filter took too long to evaluate.")
            )
            return False
        return True

    @cached_property
    def matches(self) -> list[tuple[str, dict[str, str], str]]:
        """Return matched files together with match groups and mask."""
        result: list[tuple[str, dict[str, str], str]] = []
        for path in self.repository_paths:
            if self._match_deadline_exceeded():
                return []
            try:
                if self.create_from_template:
                    match = self._get_base_mode_match(path)
                else:
                    match = self._get_classic_match(path)
            except TemplateSyntaxError:
                return []
            except TimeoutError:
                self.limit_exceeded = True
                return []
            if match and self.accepts_path(path):
                result.append(match)
            if self.limit_exceeded:
                return []
        return result

    @cached_property
    def matched_files(self):
        """Return list of matched files."""
        return [x[0] for x in self.matches]

    def _format_components(self) -> dict[str, MutableDiscoveryMatch]:
        component = self._require_component()
        if self.format_results is None:
            try:
                discovered = discover(
                    self.path, source_language=component.source_language.code
                )
            except Exception:
                report_error(
                    "Component file format discovery failed", project=component.project
                )
                self.scan_error = True
                self.add_error(
                    gettext("Could not detect translation files in the repository.")
                )
                return {}
            if discovered.truncated or bool(
                getattr(discovered, "sniff_limit_reasons", ())
            ):
                self.limit_exceeded = True
                self.add_error(
                    gettext("Translation discovery reached a resource limit.")
                )
                return {}
            self.format_results = discovered
        keys = sorted(
            {
                get_discovery_result_key(item)
                for item in self.format_results
                if item.get("file_format") == self.file_format and item.get("filemask")
            }
        )
        selected: list[DiscoveryResultKey] = []
        for key in keys:
            if self.accepts_path(discovery_path(key)):
                selected.append(key)
            if self.limit_exceeded:
                return {}
        paths = [discovery_path(key) for key in selected]
        result: dict[str, MutableDiscoveryMatch] = {}
        for key, groups in zip(selected, format_name_groups(paths), strict=True):
            _, mask, base, new_base, intermediate, language_regex = key
            if mask in result:
                self.add_error(
                    gettext("Multiple detected components use the same file mask."),
                    mask=mask,
                )
                self.scan_error = True
                return {}
            try:
                match = self.build_match_from_groups(groups, mask=mask)
            except TemplateSyntaxError:
                return {}
            result[mask] = {
                **match,
                "candidate_path": discovery_path(key),
                "base_file": base,
                "new_base": new_base,
                "intermediate": intermediate,
                "language_regex": language_regex,
            }
        return result

    def _regex_components(self) -> dict[str, MutableDiscoveryMatch]:
        result: dict[str, MutableDiscoveryMatch] = {}
        for path, groups, mask in self.matches:
            if self._match_deadline_exceeded():
                return {}
            if mask not in result:
                try:
                    result[mask] = self.build_match_from_groups(
                        groups, mask=mask, path=path
                    )
                except TemplateSyntaxError:
                    return {}
                if self.create_from_template:
                    # Base-mode matches the source/base file; translations under the
                    # rendered mask are collected separately for preview accuracy.
                    result[mask]["candidate_path"] = path
                    result[mask]["files"] = set()
                    result[mask]["languages"] = set()
                    result[mask]["files_langs"] = set()
            elif not self.create_from_template:
                result[mask]["files"].add(path)
                result[mask]["languages"].add(groups["language"])
                result[mask]["files_langs"].add((path, groups["language"]))
            else:
                try:
                    new_match = self.build_match_from_groups(
                        groups, mask=mask, path=path
                    )
                except TemplateSyntaxError:
                    return {}
                self.add_error(
                    gettext(
                        "Multiple base or new base files render to the same file "
                        "mask %(mask)s (%(existing)s and %(new)s)."
                    )
                    % {
                        "mask": mask,
                        "existing": (
                            result[mask]["base_file"]
                            or result[mask]["new_base"]
                            or result[mask]["name"]
                        ),
                        "new": (
                            new_match["base_file"]
                            or new_match["new_base"]
                            or new_match["name"]
                        ),
                    },
                    mask=mask,
                )

        return result

    @cached_property
    def matched_components(self) -> dict[str, DiscoveryMatch]:
        """Collect components and preview translations for each discovered mask."""
        by_format = self.discovery_method == "format"
        result = self._format_components() if by_format else self._regex_components()
        if (by_format or self.create_from_template) and result:
            exclude_paths = {
                mask: {
                    excluded_path
                    for excluded_path in (match["base_file"], match["new_base"])
                    if excluded_path
                }
                for mask, match in result.items()
            }
            translations_by_mask = self._collect_translations_by_mask(
                set(result),
                exclude_paths=exclude_paths,
                language_filters={
                    mask: match["language_regex"]
                    for mask, match in result.items()
                    if "language_regex" in match
                },
            )
            if self.limit_exceeded or self.template_error:
                return {}
            for mask, translations in translations_by_mask.items():
                if self._match_deadline_exceeded():
                    return {}
                for translation_path, language in translations:
                    if self._match_deadline_exceeded():
                        return {}
                    result[mask]["files"].add(translation_path)
                    result[mask]["languages"].add(language)
                    result[mask]["files_langs"].add((translation_path, language))

        return {
            mask: {
                **match,
                "files_langs": tuple(sorted(match["files_langs"])),
            }
            for mask, match in result.items()
        }

    def log(self, *args) -> None:
        if self.component:
            self.component.log_info(*args)
        else:
            LOGGER.info(*args)

    def clean_inherited_file_format_options(
        self, kwargs: dict[str, object], name: str
    ) -> None:
        """Drop inherited component options unsupported by the discovered format."""
        if kwargs.get("edit_template", True) and not self.file_format_cls.can_edit_base:
            self.log(
                "Disabling template editing for %s because it is not supported",
                name,
            )
            kwargs["edit_template"] = False

        if (
            kwargs.get("manage_units")
            and not self.file_format_cls.can_add_unit
            and not self.file_format_cls.can_delete_unit
        ):
            kwargs["manage_units"] = False
            self.log(
                "Disabling managing strings for %s because it is not supported",
                name,
            )

    def create_component(
        self,
        main: Component | None,
        match,
        *,
        background: bool = False,
        preview: bool = False,
        existing_slugs: set[str],
        existing_names: set[str],
        **kwargs,
    ):
        max_length = COMPONENT_NAME_LENGTH

        def get_val(key, extra=0):
            result = match[key]
            if len(result) > max_length - extra:
                result = result[: max_length - extra]
            return result

        # Get name and slug
        name = get_val("name") or "Component"
        slug = get_val("slug") or "component"

        # Copy attributes from main component
        explicit_fields = set(kwargs)
        for key in COPY_ATTRIBUTES:
            if (
                key not in kwargs
                and main is not None
                and should_copy_component_field(key, explicit_fields)
            ):
                kwargs[key] = getattr(main, key)
        if main is not None and self.file_format != main.file_format:
            kwargs.pop("enforced_checks", None)
            kwargs.pop("file_format_params", None)

        self.clean_inherited_file_format_options(kwargs, name)

        # Fill in repository
        if "repo" not in kwargs:
            if main is None:
                raise ValueError
            kwargs["repo"] = main.get_repo_link_url()

        # Deal with duplicate name or slug in the same (or none) category
        if slug.lower() in existing_slugs or name.lower() in existing_names:
            base_name = get_val("name", 4)
            base_slug = get_val("slug", 4)

            for i in range(1, 1000):
                name = f"{base_name} {i}"
                slug = f"{base_slug}-{i}"

                if slug.lower() in existing_slugs or name.lower() in existing_names:
                    continue
                break
        existing_slugs.add(slug.lower())
        existing_names.add(name.lower())

        # Fill in remaining attributes
        kwargs.update(
            {
                "name": name,
                "slug": slug,
                "template": match["base_file"],
                "filemask": match["mask"],
                "new_base": match["new_base"],
                "intermediate": match["intermediate"],
                "file_format": self.file_format,
                "language_regex": match.get("language_regex", self.language_re),
                "copy_from": main.pk if main else None,
                "copy_addons": self.copy_addons,
            }
        )
        apply_create_inheritance_defaults(kwargs, set(kwargs))

        # Create non-saved object for validation
        component_kwargs = kwargs.copy()
        component_kwargs.pop("copy_from")
        component_kwargs.pop("copy_addons")
        # main can be None as well
        component = Component(**component_kwargs, linked_component=main)

        # Special handling for new_lang
        try:
            component.clean_new_lang()
        except ValidationError as error:
            component.new_lang = kwargs["new_lang"] = "none"
            component.inherit_new_lang = kwargs["inherit_new_lang"] = False
            self.log("Disabling adding new languages for %s because of %s", name, error)

        # This might raise an exception
        component.full_clean()

        if preview:
            return component

        if self.user is None:
            msg = "Component discovery requires an acting user"
            raise ValueError(msg)
        kwargs["user_id"] = self.user.pk
        self.log("Creating component %s", name)

        # Can't pass objects, pass only IDs
        kwargs["project"] = kwargs["project"].pk
        kwargs["source_language"] = kwargs["source_language"].pk
        if "secondary_language" in kwargs and kwargs["secondary_language"] is not None:
            kwargs["secondary_language"] = kwargs["secondary_language"].pk
        if background:
            # Eager workers save inline under the repository lock. Never wait
            # for a rename that might itself be waiting on this repository.
            with (
                Category.category_tree_lock(kwargs["project"], timeout=0)
                if settings.CELERY_TASK_ALWAYS_EAGER
                else contextlib.nullcontext()
            ):
                # delay on commit so component is created after categories it depends on are committed
                create_component.delay_on_commit(**kwargs, in_task=True)
            return None
        return create_component(**kwargs)

    @staticmethod
    def _level_identifiers(
        project: Project,
        category_id: CategoryLevelKey,
    ) -> tuple[set[str], set[str]]:
        slugs: set[str] = set()
        names: set[str] = set()
        if isinstance(category_id, tuple):
            return slugs, names
        if category_id is None:
            component_qs = project.component_set.filter(category=None)
            category_qs = Category.objects.filter(project=project, category=None)
        else:
            component_qs = project.component_set.filter(category_id=category_id)
            category_qs = Category.objects.filter(
                project=project, category_id=category_id
            )
        slugs.update(
            slug.lower() for slug in component_qs.values_list("slug", flat=True)
        )
        names.update(
            name.lower() for name in component_qs.values_list("name", flat=True)
        )
        slugs.update(
            slug.lower() for slug in category_qs.values_list("slug", flat=True)
        )
        names.update(
            name.lower() for name in category_qs.values_list("name", flat=True)
        )
        return slugs, names

    def _validate_category_segments(
        self, main: Component, segments: tuple[str, ...]
    ) -> str | None:
        parent_depth = (
            # ruff: ignore[private-member-access]
            0 if main.category is None else main.category._get_parents_depth() + 1
        )
        if parent_depth + len(segments) > CATEGORY_DEPTH:
            return gettext("Category path exceeds the maximum nesting depth.")

        parent = main.category
        project = main.project
        for segment in segments:
            slug = slugify(segment)
            if not slug:
                return gettext("Category path contains an invalid segment.")
            if (
                len(segment) > COMPONENT_NAME_LENGTH
                or len(slug) > COMPONENT_NAME_LENGTH
            ):
                return gettext("Category path contains a segment that is too long.")

            if parent is None or parent.pk is not None:
                if project.component_set.filter(category=parent, slug=slug).exists():
                    return gettext(
                        'Category path conflicts with an existing component at segment "%(segment)s".'
                    ) % {"segment": segment}
                if project.component_set.filter(category=parent, name=segment).exists():
                    return gettext(
                        'Category path conflicts with an existing component at segment "%(segment)s".'
                    ) % {"segment": segment}

            if parent is None or parent.pk is not None:
                existing = Category.objects.filter(
                    project=project, category=parent, slug=slug
                ).first()
                if existing is not None:
                    parent = existing
                    continue

            if parent is not None and parent.pk is None:
                ancestor = parent.category
            else:
                ancestor = parent
            parent = Category(
                name=segment,
                slug=slug,
                project=project,
                category=ancestor,
            )
        return None

    def _walk_category_chain(
        self,
        main: Component,
        segments: tuple[str, ...],
        identifier_cache: dict[CategoryLevelKey, tuple[set[str], set[str]]],
        created_paths: list[str],
        *,
        preview: bool,
    ) -> tuple[Category | None, CategoryLevelKey]:
        cache_key = (main.category_id, segments)
        if not preview:
            cached = self._category_chain_cache.get(cache_key)
            if cached is not None:
                return cached, cached.pk

        parent = main.category
        parent_key: CategoryLevelKey = main.category_id
        anchor_id = main.category_id
        virtual_segments: tuple[str, ...] = ()
        project = main.project
        for segment in segments:
            slug = slugify(segment)
            existing = None
            if not virtual_segments:
                existing = Category.objects.filter(
                    project=project, category=parent, slug=slug
                ).first()
            if existing is not None:
                parent = existing
                parent_key = existing.pk
                anchor_id = existing.pk
                continue

            child_segments = (*virtual_segments, slug)
            child_key: CategoryLevelKey = (anchor_id, child_segments)
            if preview and child_key in identifier_cache:
                parent_key = child_key
                virtual_segments = child_segments
                continue

            if parent_key not in identifier_cache:
                identifier_cache[parent_key] = self._level_identifiers(
                    project, parent_key
                )
            level_slugs, level_names = identifier_cache[parent_key]
            if slug.lower() in level_slugs or segment.lower() in level_names:
                raise ValidationError(
                    gettext(
                        'Category path conflicts with a component queued for creation at segment "%(segment)s".'
                    )
                    % {"segment": segment}
                )
            level_slugs.add(slug.lower())
            level_names.add(segment.lower())

            if preview:
                parent_key = child_key
                virtual_segments = child_segments
                identifier_cache[parent_key] = (set(), set())
                continue

            category = Category(
                name=segment, slug=slug, project=project, category=parent
            )
            try:
                with transaction.atomic():
                    category.full_clean()
                    category.save(created_paths=created_paths)
            except (IntegrityError, ValidationError):
                existing = Category.objects.filter(
                    project=project, category=parent, slug=slug
                ).first()
                if existing is None:
                    raise
                category = existing
            level_slugs.add(category.slug.lower())
            level_names.add(category.name.lower())
            parent = category
            parent_key = category.pk
            identifier_cache[parent_key] = (set(), set())

        if not preview and parent is not None:
            self._category_chain_cache[cache_key] = parent
        return parent, parent_key

    def get_category_skip_reason(
        self, main: Component, match: DiscoveryMatch
    ) -> str | None:
        if "category" not in self.path_match.groupindex:
            return None
        segments = match["category_path"]
        if not segments:
            return None
        cache_key = (main.category_id, segments)
        if cache_key in self._category_validation_cache:
            return self._category_validation_cache[cache_key]
        reason = self._validate_category_segments(main, segments)
        self._category_validation_cache[cache_key] = reason
        return reason

    def cleanup(self, main, processed, preview=False):
        with acting_user_context(self.user):
            deleted = []
            for component in main.linked_children.exclude(pk__in=processed):
                if component.has_template():
                    # Valid template?
                    if os.path.exists(component.get_template_filename()):
                        continue
                elif component.new_base:
                    # Valid new base?
                    if os.path.exists(component.get_new_base_filename()):
                        continue
                elif component.get_mask_matches():
                    continue

                # Delete as needed files seem to be missing
                deleted.append((None, component))
                if not preview:
                    component.delete()

            return deleted

    def get_skip_reason(self, match):
        component = self._require_component()
        # Skip matches to main component
        if match["mask"] == component.filemask:
            return gettext("File mask matches the main component.")

        for param in ("base_file", "new_base", "intermediate"):
            name = match[param]
            if not name:
                continue
            try:
                fullname = component.get_validated_component_filename(name)
            except ValidationError:
                fullname = None
            if not fullname or not os.path.exists(fullname):
                return gettext("{filename} ({parameter}) does not exist.").format(
                    filename=name,
                    parameter=param,
                )

        return None

    def _perform_deferred_category_writes(
        self, component: Component, *, remove: bool, background: bool
    ) -> ComponentDiscovery:
        with (
            Category.category_tree_lock(component.project_id),
            component.repository.lock,
        ):
            discovery = type(self)(component, user=self.user, **self.configuration)
            # ruff: ignore[private-member-access]
            discovery._category_writes_deferred = True
            try:
                discovery.perform(remove=remove, background=background)
            finally:
                # ruff: ignore[private-member-access]
                discovery._category_writes_deferred = False
            return discovery

    def _run_deferred_category_writes(
        self,
        component_id: int,
        *,
        remove: bool,
        background: bool,
        activity_log_id: int | None,
    ) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.addons.discovery import finalize_deferred_discovery_log

        def execute() -> None:
            discovery: ComponentDiscovery | None = None
            error: Exception | None = None
            try:
                component = Component.objects.filter(pk=component_id).first()
                if component is not None:
                    discovery = self._perform_deferred_category_writes(
                        component, remove=remove, background=background
                    )
            except Exception as caught:
                if isinstance(caught, DjangoDatabaseError):
                    raise
                error = caught
                component = Component.objects.filter(pk=component_id).first()
                if component is not None:
                    report_error(
                        "Deferred component discovery failed",
                        project=component.project,
                        exception=error,
                    )
            finalize_deferred_discovery_log(activity_log_id, discovery, error)

        if transaction.get_connection().in_atomic_block:
            transaction.on_commit(execute)
        else:
            execute()

    def perform(
        self,
        preview=False,
        remove=False,
        background=False,
        activity_log_id: int | None = None,
    ):
        with acting_user_context(self.user):
            main = self._require_component()
            if not preview and self.user is None:
                msg = "Component discovery requires an acting user"
                raise ValueError(msg)
            created: list[tuple[DiscoveryMatch, Component | None]] = []
            matched: list[tuple[DiscoveryMatch, Component]] = []
            deleted: list[tuple[None, Component]] = []
            skipped: list[tuple[DiscoveryMatch, str]] = []
            processed: set[int] = set()

            discovered = self.matched_components
            if self.limit_exceeded or self.template_error or self.scan_error:
                return created, matched, deleted, skipped

            if (
                not preview
                and "category" in self.path_match.groupindex
                and main.repository.lock.is_locked
                and not self._category_writes_deferred
            ):
                component_id = main.pk

                def run_after_unlock() -> None:
                    self._run_deferred_category_writes(
                        component_id,
                        remove=remove,
                        background=background,
                        activity_log_id=activity_log_id,
                    )

                self.category_writes_scheduled = True
                main.repository.lock.call_on_release(
                    capture_change_origin(run_after_unlock)
                )
                return created, matched, deleted, skipped

            existing_children: dict[str, Component] = {
                component.filemask: component
                for component in main.linked_children.all()
            }
            identifier_cache: dict[CategoryLevelKey, tuple[set[str], set[str]]] = {}
            # category_id to tuple of (slugs, names)
            self._category_chain_cache = {}
            self._category_validation_cache = {}

            for match in discovered.values():
                skip_reason = self.get_skip_reason(match)
                if skip_reason is not None:
                    skipped.append((match, skip_reason))
                    continue

                found = existing_children.get(match["mask"])
                if found is not None:
                    matched.append((match, found))
                    processed.add(found.id)
                    continue

                skip_reason = self.get_category_skip_reason(main, match)
                if skip_reason is not None:
                    skipped.append((match, skip_reason))
                    continue

                identifier_snapshot = {
                    category_id: (set(slugs), set(names))
                    for category_id, (slugs, names) in identifier_cache.items()
                }
                chain_snapshot = dict(self._category_chain_cache)
                created_category_paths: list[str] = []
                try:
                    with transaction.atomic():
                        create_kwargs, level_identifiers = (
                            self._resolve_match_category_target(
                                main,
                                match,
                                preview=preview,
                                identifier_cache=identifier_cache,
                                created_paths=created_category_paths,
                            )
                        )
                        existing_slugs, existing_names = level_identifiers
                        component = self.create_component(
                            main,
                            match,
                            background=background,
                            preview=preview,
                            existing_slugs=existing_slugs,
                            existing_names=existing_names,
                            **create_kwargs,
                        )
                except Exception as error:
                    # create_path() records a directory only after it exists, so
                    # this leaves pre-existing and partially created paths in place.
                    for path in created_category_paths:
                        remove_tree(path, ignore_errors=True)
                    if not isinstance(error, ValidationError):
                        raise
                    # Restore caches to the state from before this match so
                    # rolled-back category objects and reservations are
                    # discarded, while slug/name reservations for already
                    # queued background creates are kept.
                    identifier_cache.clear()
                    identifier_cache.update(identifier_snapshot)
                    self._category_chain_cache = chain_snapshot
                    skipped.append((match, str(error)))
                else:
                    if component is not None and component.id:
                        processed.add(component.id)
                    created.append((match, component))

            if remove:
                deleted = self.cleanup(main, processed, preview)

            return created, matched, deleted, skipped

    def _resolve_match_category_target(
        self,
        main: Component,
        match: DiscoveryMatch,
        *,
        preview: bool,
        identifier_cache: dict[CategoryLevelKey, tuple[set[str], set[str]]],
        created_paths: list[str],
    ) -> tuple[dict[str, object], tuple[set[str], set[str]]]:
        target_category_key: CategoryLevelKey = main.category_id
        create_kwargs: dict[str, object] = {}
        if match["category_path"]:
            category, target_category_key = self._walk_category_chain(
                main,
                match["category_path"],
                identifier_cache,
                created_paths,
                preview=preview,
            )
            if category is not None:
                create_kwargs["category_id"] = category.pk

        if target_category_key not in identifier_cache:
            identifier_cache[target_category_key] = self._level_identifiers(
                main.project, target_category_key
            )
        return create_kwargs, identifier_cache[target_category_key]
