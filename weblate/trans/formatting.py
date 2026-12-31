# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import partial
from html import escape as html_escape
from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, ngettext, pgettext

from weblate.lang.models import Language, Plural
from weblate.trans.models import Category, Component, Project, Translation, Unit
from weblate.trans.source_snapshot import SourceSnapshot
from weblate.trans.specialchars import get_display_char
from weblate.trans.util import split_plural
from weblate.utils.diff import Differ
from weblate.utils.html import format_html_join_comma, list_to_tuples
from weblate.utils.search import SearchHighlight, parse_highlight
from weblate.utils.stats import CategoryLanguage, ProjectLanguage, WorkspaceLanguage
from weblate.utils.templatetags.icons import icon
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Generator

    from django.db.models import Model
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import User
    from weblate.utils.search import SearchHighlightField
    from weblate.utils.stats import GhostStats

SPACE_START = '<span class="hlspace"><span class="space-space">'
SPACE_NL_START = '<span class="hlspace"><span class="space-nl">'
SPACE_MIDDLE_1 = "</span>"
SPACE_MIDDLE_2 = '<span class="space-space">'
SPACE_END = "</span></span>"
SPACE_NL_END = "</span></span><br>"

GLOSSARY_TEMPLATE = """<span class="glossary-term" title="{}">"""
MAX_GLOSSARY_HIGHLIGHT_COVERAGE = 200_000
MAX_GLOSSARY_TOOLTIP_SIZE = 2_000_000

# This should match whitespace_regex in weblate/static/editor/highlight.js
WHITESPACE_REGEX = (
    r"(\t|\u00A0|\u00AD|\u1680|\u2000|\u2001|\u2002|\u2003|"
    r"\u2004|\u2005|\u2006|\u2007|\u2008|\u2009|\u200A|"
    r"\u202F|\u205F|\u3000)"
)
WHITESPACE_RE = re.compile(WHITESPACE_REGEX, re.MULTILINE)
# Whitespace characters rendered with a dedicated marker, others use space-space.
# This should match the hlspace inside tokens in weblate/static/editor/highlight.js
WHITESPACE_CLASSES = {
    "\t": "space-tab",
    "\u00a0": "space-nbsp",
    "\u2007": "space-nbsp",
    "\u2009": "space-thin",
    "\u202f": "space-narrow-nbsp",
}
NEWLINE_RE = re.compile(r"(\r\n|\r|\n)", re.MULTILINE)
MULTISPACE_RE = re.compile(r"(  +| $|^ )", re.MULTILINE)
COMPACT_SPACE_RUN_LENGTH = 8
ESCAPE_RE = re.compile(r"""['"&<>]""")

SOURCE_LINK = (
    '<a href="{0}" target="_blank" rel="noopener noreferrer"'
    ' class="{2}" dir="ltr" tabindex="-1">{1}</a>'
)
HLCHECK = '<span class="hlcheck" data-value="{}"><span class="highlight-number"></span>'


class Formatter:
    def __init__(
        self,
        idx,
        value,
        unit,
        glossary,
        diff,
        search_match: SearchHighlight | str | None,
        match,
        *,
        whitespace: bool = True,
        search_field: SearchHighlightField | None = None,
        differ: Differ | None = None,
    ) -> None:
        # Inputs
        self.idx = idx
        self.cleaned_value = self.value = value
        self.unit = unit
        self.glossary = glossary
        self.diff = diff
        self.search_match = (
            parse_highlight(search_match)
            if isinstance(search_match, str)
            else search_match
        )
        self.search_field = search_field
        self.match = match
        # Tags output
        self.tags: dict[int, list[str]] = defaultdict(list)
        self.differ = differ or Differ()
        self.whitespace = whitespace

    def insert_before_opening_tags(self, position: int, tag: str) -> None:
        """Insert a tag after closers and before any opening tags at a position."""
        current = self.tags[position]
        insert_at = len(current)
        for index, current_tag in enumerate(current):
            if not current_tag.startswith("</"):
                insert_at = index
                break
        current.insert(insert_at, tag)

    def parse(self, *, compact_spaces: bool = True) -> None:
        if self.unit:
            self.parse_highlight()
        if self.glossary:
            self.parse_glossary()
        if self.search_match:
            self.parse_search()
        if self.whitespace:
            self.parse_whitespace(compact_spaces=compact_spaces and self.diff is None)
        if self.diff:
            self.parse_diff()

    def parse_diff(self) -> None:  # ruff: ignore[complex-structure]
        """Highlights diff, including extra whitespace."""
        diff = self.differ.compare(self.value, self.diff[self.idx]) or []
        offset = 0
        for op, data in diff:
            if op == self.differ.DIFF_DELETE:
                formatter = Formatter(
                    0,
                    data,
                    self.unit,
                    self.glossary,
                    None,
                    self.search_match,
                    self.match,
                    search_field=self.search_field,
                )
                formatter.parse(compact_spaces=False)
                self.tags[offset].append(f"<del>{formatter.format()}</del>")
            elif op == self.differ.DIFF_INSERT:
                end = offset + len(data)
                # Rearrange space highlighting
                move_space = False
                start_space = -1
                start_nl = -1
                append_end = True
                if offset in self.tags:
                    for pos, tag in enumerate(self.tags[offset]):
                        if tag == SPACE_MIDDLE_2:
                            self.tags[offset][pos] = SPACE_MIDDLE_1
                            move_space = True
                            break
                        if tag == SPACE_START:
                            start_space = pos
                            break
                        if tag == SPACE_NL_START:
                            start_nl = pos
                            break

                if start_space != -1:
                    self.tags[offset].insert(start_space, "<ins>")
                    last_middle = None
                    for i in range(len(data)):
                        tagoffset = offset + i + 1
                        if tagoffset not in self.tags:
                            continue
                        for pos, tag in enumerate(self.tags[tagoffset]):
                            if tag == SPACE_END:
                                # Whitespace ends within <ins>
                                start_space = -1
                                break
                            if tag == SPACE_MIDDLE_2:
                                last_middle = (tagoffset, pos)
                        if start_space == -1:
                            break
                    if start_space != -1 and last_middle is not None:
                        self.tags[tagoffset][pos] = SPACE_MIDDLE_1

                elif start_nl != -1:
                    # The line break is always one char wide, so we do not
                    # need the complex logic used for generic whitespace
                    start_tag = self.tags[offset].pop(start_nl)
                    self.tags[end].insert(0, "<ins>")
                    self.tags[end].insert(1, start_tag)
                    self.tags[end].append("</ins>")
                    append_end = False

                else:
                    self.tags[offset].append("<ins>")
                if move_space:
                    self.tags[offset].append(SPACE_START)
                if append_end:
                    self.insert_before_opening_tags(end, "</ins>")
                if start_space != -1:
                    self.tags[end].append(SPACE_START)

                # Rearange other tags
                open_tags = 0
                process = False
                for i in range(offset, end + 1):
                    remove = []
                    for pos, tag in enumerate(self.tags[i]):
                        if not process:
                            if tag.startswith("<ins"):
                                process = True
                            continue
                        if tag.startswith("</ins>"):
                            break
                        if tag.startswith("<span"):
                            open_tags += 1
                        elif tag.startswith("</span"):
                            if open_tags == 0:
                                # Remove tags spanning over <ins>
                                remove.append(pos)
                                found = None
                                for back in range(offset - 1, 0, -1):
                                    for child_pos, child in reversed(
                                        list(enumerate(self.tags[back]))
                                    ):
                                        if child.startswith("<span"):
                                            found = child_pos
                                            break
                                    if found is not None:
                                        del self.tags[back][found]
                                        break
                            else:
                                open_tags -= 1
                    # Remove closing tags (do this outside the loop)
                    for pos in reversed(remove):
                        del self.tags[i][pos]

                offset = end
            elif op == self.differ.DIFF_EQUAL:
                offset += len(data)

    def parse_highlight(self) -> None:
        """Highlights unit placeables."""
        # Importing the check registry here would create a cycle for checks which use
        # Formatter and would make every formatting helper user load all checks.
        from weblate.checks.utils import (  # ruff: ignore[import-outside-top-level]
            highlight_string,
        )

        highlights = highlight_string(self.value, self.unit)
        cleaned_value = list(self.value)
        tag_end = 0
        for highlight in highlights:
            if tag := highlight.html_tag:
                start, end = tag.start, tag.end
                if start >= tag_end:
                    self.tags[start].append(
                        format_html(
                            '<span class="hlcheck html-insertion" data-value="{}">'
                            '<span class="highlight-number"></span>',
                            self.value[start:end],
                        )
                    )
                    self.tags[end].insert(0, "</span>")
                    tag_end = end
                opening = '<span class="token placeable">'
            elif highlight.start < tag_end:
                # Keep embedded format placeholders visible under the single
                # insertion action for the entire tag.
                opening = '<span class="token placeable">'
            else:
                opening = format_html(HLCHECK, highlight.text)
            self.tags[highlight.start].append(opening)
            self.tags[highlight.end].insert(0, "</span>")
            cleaned_value[highlight.start : highlight.end] = [" "] * (
                highlight.end - highlight.start
            )

        # Prepare cleaned up value for glossary terms (we do not want to extract those
        # from format strings)
        self.cleaned_value = "".join(cleaned_value)

    @staticmethod
    def format_terms(terms):
        forbidden = []
        nontranslatable = []
        translations = []
        for term in terms:
            flags = term.all_flags
            target = html_escape(term.target)
            source = html_escape(term.source)
            # Translators: Glossary term formatting used in a tooltip
            formatted = pgettext("glossary term", "{target} [{source}]").format(
                source=source, target=target
            )
            if "read-only" in flags:
                nontranslatable.append(source)
            elif not target:
                continue
            elif "forbidden" in flags:
                forbidden.append(formatted)
            else:
                translations.append(formatted)

        output = []
        if forbidden:
            output.append(
                "\n".join(
                    (
                        ngettext(
                            "Forbidden translation:",
                            "Forbidden translations:",
                            len(forbidden),
                        ),
                        *forbidden,
                    )
                )
            )
        if nontranslatable:
            output.append(
                "\n".join(
                    (
                        ngettext(
                            "Untranslatable term:",
                            "Untranslatable terms:",
                            len(nontranslatable),
                        ),
                        *nontranslatable,
                    )
                )
            )
        if translations:
            output.append(
                "\n".join(
                    (
                        ngettext(
                            "Glossary term:",
                            "Glossary terms:",
                            len(translations),
                        ),
                        *translations,
                    )
                )
            )
        return "\n\n".join(output)

    def parse_glossary(self) -> None:
        """Highlights glossary entries."""
        # Annotate string with glossary terms
        locations = defaultdict(list)
        coverage = 0
        for term in self.glossary:
            for start, end in term.glossary_positions:
                # Skip terms whose parts belong to placeholders
                if self.cleaned_value[start:end].lower() != term.source.lower():
                    continue

                coverage += end - start
                if coverage > MAX_GLOSSARY_HIGHLIGHT_COVERAGE:
                    return
                for i in range(start, end):
                    locations[i].append(term)
                locations[end].extend([])

        # Bound the HTML before formatting potentially repeated, long tooltip text.
        # Escape can expand each source and target character to at most six bytes.
        tooltip_size = 0
        last_entries: list[Unit] = []
        for entries in (locations[position] for position in sorted(locations)):
            if entries and entries != last_entries:
                tooltip_size += sum(
                    6 * (len(term.source) + len(term.target)) + 128 for term in entries
                )
                if tooltip_size > MAX_GLOSSARY_TOOLTIP_SIZE:
                    return
            last_entries = entries

        # Render span tags for each glossary term match
        last_entries = []
        for position, entries in sorted(locations.items()):
            if last_entries and entries != last_entries:
                self.tags[position].insert(0, "</span>")

            if entries and entries != last_entries:
                self.tags[position].append(
                    GLOSSARY_TEMPLATE.format(self.format_terms(entries))
                )
            last_entries = entries

    def parse_search(self) -> None:
        """Highlights search matches."""
        tag = self.match
        if self.match == "search":
            tag = "hlmatch"

        start_tag = format_html('<span class="{}">', tag)
        end_tag = "</span>"

        if self.search_match is None:
            return
        for start, end in self.search_match.finditer(self.value, self.search_field):
            self.insert_before_opening_tags(start, start_tag)
            self.insert_before_opening_tags(end, end_tag)

    def parse_whitespace(self, *, compact_spaces: bool) -> None:
        """Highlight whitespaces."""
        value = self.value

        for match in NEWLINE_RE.finditer(value):
            self.tags[match.start()].append(SPACE_NL_START)
            self.tags[match.end()].insert(0, SPACE_NL_END)

        boundaries = None
        for match in MULTISPACE_RE.finditer(value):
            start, end = match.span()
            if compact_spaces and end - start >= COMPACT_SPACE_RUN_LENGTH:
                if boundaries is None:
                    boundaries = sorted(self.tags)
                # Keep compact spans inside any existing annotations.
                first = bisect_right(boundaries, start)
                last = bisect_left(boundaries, end)
                for stop in (*boundaries[first:last], end):
                    self.tags[start].append('<span class="hlspace space-run">')
                    self.tags[stop].insert(0, "</span>")
                    start = stop
                continue
            self.tags[start].append(SPACE_START)
            for i in range(start + 1, end):
                self.tags[i].insert(0, SPACE_MIDDLE_1)
                self.tags[i].append(SPACE_MIDDLE_2)
            self.tags[end].insert(0, SPACE_END)

        for match in WHITESPACE_RE.finditer(value):
            whitespace = match.group(0)
            cls = WHITESPACE_CLASSES.get(whitespace, "space-space")
            title = get_display_char(whitespace)[0]
            self.tags[match.start()].append(
                format_html(
                    '<span class="hlspace"><span class="{}" title="{}">', cls, title
                )
            )
            self.tags[match.end()].insert(0, "</span></span>")

    def format_generator(self) -> Generator[str]:
        tags = self.tags
        value = self.value
        current: list[str]
        replacements: dict[int, str] = {}

        # Extract tag positions
        positions: set[int] = set(tags.keys())

        # Avoid processing trailing tags in the loop
        positions.discard(len(value))

        # Replace special characters "&", "<" and ">" to HTML-safe sequences.
        # This is like html.escape but inline
        for match in ESCAPE_RE.finditer(value):
            position = match.start()
            positions.add(position)
            char = match.group()
            if char == "&":
                next_output = "&amp;"
            elif char == "<":
                next_output = "&lt;"
            elif char == ">":
                next_output = "&gt;"
            elif char == '"':
                next_output = "&quot;"
            elif char == "'":
                next_output = "&#x27;"
            else:
                raise ValueError(char)
            replacements[position] = next_output

        previous_start = 0
        for pos in sorted(positions):
            # String up to current position
            yield value[previous_start:pos]

            if pos in tags:
                current = tags[pos]
                # Special case for leading/trailing whitespace char in diff
                if (
                    current
                    and value[pos] == " "
                    and "<ins>" in current
                    and SPACE_START not in current
                ):
                    current.append(SPACE_START)
                    tags[pos + 1].insert(0, SPACE_END)

                elif pos + 1 in tags:
                    next_tags = tags[pos + 1]
                    if (
                        next_tags
                        and value[pos] == " "
                        and "</ins>" in next_tags
                        and SPACE_END not in next_tags
                        and SPACE_MIDDLE_1 not in next_tags
                    ):
                        current.append(SPACE_START)
                        next_tags.insert(0, SPACE_END)

                # Tags
                yield from current

            if pos in replacements:
                # HTML escaped string
                yield replacements[pos]
                previous_start = pos + 1
            else:
                previous_start = pos

        yield value[previous_start:]

        # Trailing tags
        yield from tags[len(value)]

    def format(self):
        # Safe to mark because format_generator escapes raw string content inline
        # and only emits formatter-controlled markup for diffs/highlights/tooltips.
        return mark_safe("".join(self.format_generator()))  # ruff: ignore[suspicious-mark-safe-usage]


def format_unit_target(
    unit,
    *,
    value: str | None = None,
    diff=None,
    search_match: SearchHighlight | str | None = None,
    match: str = "search",
    simple: bool = False,
    wrap: bool = False,
    show_copy: bool = False,
):
    return format_translation(
        plurals=unit.get_target_plurals() if value is None else split_plural(value),
        language=unit.translation.language,
        plural=unit.translation.plural,
        unit=unit,
        diff=diff,
        search_match=search_match,
        search_field="target",
        match=match,
        simple=simple,
        wrap=wrap,
        show_copy=show_copy,
    )


def get_source_changes(unit: Unit) -> list[dict]:
    """Keep source diffs comparable only when both sides share plural metadata."""
    language = unit.effective_source_language
    plural = unit.effective_source_plural
    metadata = unit.details.get("translation_parent", {})
    previous_data = metadata.get("previous")
    previous = SourceSnapshot.from_dict(previous_data) if previous_data else None
    separate = previous is not None and previous.rules != unit.source_snapshot.rules
    sources = []
    if separate and previous is not None:
        sources.append(
            {
                "label": gettext("Previous source"),
                "value": previous.text,
                "language": previous.language,
                "plural": previous.plural,
                "diff": None,
            }
        )
    sources.append(
        {
            "label": gettext("Source") if separate else "",
            "value": unit.effective_source,
            "language": language,
            "plural": plural,
            "diff": None if separate else unit.effective_previous_source,
        }
    )
    return sources


def format_unit_source(
    unit,
    *,
    value: str | None = None,
    language: Language | None = None,
    plural: Plural | None = None,
    diff=None,
    search_match: SearchHighlight | str | None = None,
    match: str = "search",
    simple: bool = False,
    glossary=None,
    wrap: bool = False,
    show_copy: bool = False,
):
    if language is None:
        language = (
            unit.effective_source_language
            if value is None
            else unit.translation.component.source_language
        )
    if plural is None:
        plural = (
            unit.effective_source_plural
            if value is None
            else unit.source_unit.translation.plural
        )
    return format_translation(
        plurals=unit.get_effective_source_plurals()
        if value is None
        else split_plural(value),
        language=language,
        plural=plural,
        unit=unit,
        diff=diff,
        search_match=search_match,
        search_field="source",
        match=match,
        simple=simple,
        glossary=glossary,
        wrap=wrap,
        show_copy=show_copy,
    )


def format_source_string(
    value: str,
    unit,
    *,
    search_match: SearchHighlight | str | None = None,
    search_field: SearchHighlightField | None = "source",
    match: str = "search",
    simple: bool = False,
    glossary=None,
    wrap: bool = False,
    whitespace: bool = True,
):
    """Format simple string as in the unit source language."""
    return format_translation(
        plurals=[value],
        language=unit.translation.component.source_language,
        plural=unit.translation.plural,
        search_match=search_match,
        search_field=search_field,
        match=match,
        simple=simple,
        wrap=wrap,
        whitespace=whitespace,
    )


def format_language_string(
    value: str,
    translation,
    *,
    diff=None,
):
    """Format simple string as in the language."""
    return format_translation(
        plurals=split_plural(value),
        language=translation.language,
        plural=translation.plural,
        diff=diff,
    )


def format_translation(  # ruff: ignore[too-many-parameters]
    plurals: list[str],
    language=None,
    *,
    plural=None,
    diff=None,
    search_match: SearchHighlight | str | None = None,
    search_field: SearchHighlightField | None = None,
    simple: bool = False,
    wrap: bool = False,
    unit=None,
    match: str = "search",
    glossary=None,
    whitespace: bool = True,
    show_copy: bool = False,
):
    """Nicely formats translation text possibly handling plurals or diff."""
    is_multivalue = unit is not None and unit.translation.component.is_multivalue

    if plural is None:
        plural = language.plural

    # Split diff plurals
    if diff is not None:
        diff = split_plural(diff)
        # Previous message did not have to be a plural
        while len(diff) < len(plurals):
            diff.append(diff[0])

    # Parse the search query once for all plurals
    if isinstance(search_match, str):
        search_match = parse_highlight(search_match)

    # We will collect part for each plural
    parts = []
    has_content = False
    differ = Differ()

    for idx, text in enumerate(plurals):
        formatter = Formatter(
            idx,
            text,
            unit,
            glossary,
            diff,
            search_match,
            match,
            whitespace=whitespace,
            search_field=search_field,
            differ=differ,
        )
        formatter.parse()

        # Show label for plural (if there are any)
        title = ""
        if len(plurals) > 1 and not is_multivalue:
            title = plural.get_plural_name(idx)

        # Join paragraphs
        content = formatter.format()

        parts.append(
            {
                "title": title,
                "content": content,
                "copy": escape(text) if show_copy else "",
            }
        )
        has_content |= bool(content)

    return {
        "simple": simple,
        "wrap": wrap,
        "items": parts,
        "language": language,
        "unit": unit,
        "has_content": has_content,
    }


def unit_state_class(unit) -> str:
    """Return state flags."""
    if unit.has_failing_check:
        return "unit-state-bad"
    if not unit.translated:
        return "unit-state-todo"
    if unit.approved or (unit.readonly and unit.translation.enable_review):
        return "unit-state-approved"
    return "unit-state-translated"


def unit_state_icon(unit) -> str:
    """Render an icon for the string state, empty for untranslated strings."""
    if unit.readonly:
        name = "state/lock.svg"
    elif unit.approved:
        name = "state/check-all.svg"
    elif unit.fuzzy:
        name = "state/pencil.svg"
    elif unit.translated:
        name = "state/check.svg"
    else:
        return ""
    label = unit.get_state_display()
    # The label carries the state for screen readers, so it is not conveyed by
    # the icon shape alone.
    return format_html(
        '<span class="state-icon unit-state-icon" role="img" aria-label="{}" '
        'title="{}">{}</span>',
        label,
        label,
        icon(name),
    )


def unit_state_title(unit) -> str:
    state = [unit.get_state_display()]
    checks = unit.active_checks
    if checks:
        state.append(
            f"{pgettext('String state', 'Failing checks:')} {format_html_join_comma('{}', list_to_tuples(checks))}"
        )
    checks = unit.dismissed_checks
    if checks:
        state.append(
            f"{pgettext('String state', 'Dismissed checks:')} {format_html_join_comma('{}', list_to_tuples(checks))}"
        )
    if unit.has_comment:
        state.append(pgettext("String state", "Commented"))
    if unit.has_suggestion:
        state.append(pgettext("String state", "Suggested"))
    if unit.automatically_translated:
        state.append(pgettext("String state", "Automatically translated"))
    if "forbidden" in unit.all_flags:
        state.append(gettext("This translation is forbidden."))
    return "; ".join(state)


def try_linkify_filename(
    text,
    filename: str,
    line: str,
    unit: Unit,
    user: User | None,
    link_class: str = "",
    is_translation: bool = False,
):
    """
    Attempt to convert `text` to a repo link to `filename:line`.

    If the `text` is prefixed with http:// or https://, the
    link will be an absolute link to the specified resource.
    """
    link = None
    if re.search(r"^https?://", text):
        link = text
    elif user:
        link = unit.translation.component.get_repoweb_link(
            filename,
            line,
            user.profile.editor_link,
            user=user,
            is_translation=is_translation,
            editor_template=True,
        )
    if link:
        return format_html(SOURCE_LINK, link, text, link_class)
    return text


def get_glossary_badge(component: Component | GhostStats) -> StrOrPromise:
    if isinstance(component, Component) and component.is_glossary:
        return format_html(
            '<span class="badge label-{}">{}</span>',
            component.glossary_color,
            gettext("Glossary"),
        )
    return ""


def get_breadcrumbs(  # ruff: ignore[complex-structure]
    path_object,
    *,
    flags: bool = True,
    only_names: bool = False,
    resolve_workspace: bool = False,
    project: Project | None = None,
) -> Generator[str | tuple[str, str]]:
    def with_url(
        name: Model | int | str, url: str | None = None
    ) -> str | tuple[str, str]:
        if not isinstance(name, str):
            name = str(name)
        if only_names:
            return name
        if url is None:
            url = path_object.get_absolute_url()
        return url, name

    def workspace_name(workspace: Workspace) -> str:
        return (
            workspace.get_display_name()
            if resolve_workspace
            else workspace.stored_label
        )

    parent_breadcrumbs = partial(
        get_breadcrumbs,
        flags=flags,
        only_names=only_names,
        resolve_workspace=resolve_workspace,
    )

    if isinstance(path_object, Unit):
        yield from parent_breadcrumbs(path_object.translation)
        yield with_url(path_object.pk)
    elif isinstance(path_object, Translation):
        yield from parent_breadcrumbs(path_object.component)
        yield with_url(path_object.language)
    elif isinstance(path_object, Component):
        if path_object.category:
            yield from parent_breadcrumbs(
                path_object.category, project=path_object.project
            )
        else:
            yield from parent_breadcrumbs(path_object.project)
        name = path_object.name
        if flags:
            name = format_html("{}{}", name, get_glossary_badge(path_object))
        yield with_url(name)
    elif isinstance(path_object, Category):
        project = project if project is not None else path_object.project
        if path_object.category:
            yield from parent_breadcrumbs(path_object.category, project=project)
        else:
            yield from parent_breadcrumbs(project)
        yield with_url(path_object.name)
    elif isinstance(path_object, Project):
        workspace = path_object.workspace
        if workspace is not None:
            yield with_url(workspace_name(workspace), workspace.get_absolute_url())
        yield with_url(path_object.name)
    elif isinstance(path_object, WorkspaceLanguage):
        yield from parent_breadcrumbs(path_object.workspace)
        yield with_url(path_object.language)
    elif isinstance(path_object, Workspace):
        yield with_url(workspace_name(path_object))
    elif isinstance(path_object, Language):
        yield with_url(gettext("Languages"), url=reverse("languages"))
        yield with_url(path_object)
    elif isinstance(path_object, ProjectLanguage):
        yield from parent_breadcrumbs(path_object.project)
        yield with_url(path_object.language)
    elif isinstance(path_object, CategoryLanguage):
        project = path_object.category.project
        if path_object.category.category:
            yield from parent_breadcrumbs(
                path_object.category.category, project=project
            )
        else:
            yield from parent_breadcrumbs(project)
        yield (
            path_object.category.get_absolute_url(),
            path_object.category.name,
        )
        yield with_url(path_object.language)
    else:
        msg = f"No breadcrumbs for {path_object}"
        raise TypeError(msg)
