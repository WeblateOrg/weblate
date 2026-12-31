# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import re
from copy import copy
from functools import reduce
from itertools import batched
from threading import local
from typing import TYPE_CHECKING, cast

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from django.utils.html import linebreaks
from django.utils.safestring import mark_safe
from markdown_it import MarkdownIt
from markdown_it.token import Token

from weblate.accounts.visibility import can_view_profile
from weblate.auth.models import User
from weblate.trans.defines import USERNAME_LENGTH
from weblate.utils.errors import report_error

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from django.contrib.auth.models import AnonymousUser
    from django.db.models import QuerySet
    from markdown_it.renderer import RendererHTML
    from markdown_it.rules_core import StateCore

    from weblate.trans.models import Change, Comment

MENTION_RE = re.compile(
    rf"(?<![\w@])(@(?![\w.@+-]{{{USERNAME_LENGTH + 1}}})"
    rf"(?:[\w@+-][\w.@+-]{{0,{USERNAME_LENGTH - 2}}}\w|\w))\b"
)
MAX_MENTION_USERS = 100
MAX_MENTION_LINKS = 100
HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
EMAIL_AUTOLINK_RE = re.compile(r"mailto:[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_parsers = local()


def _mention_names(text: str) -> dict[str, str]:
    usernames: dict[str, str] = {}
    for match in MENTION_RE.finditer(text):
        username = match[1][1:]
        usernames.setdefault(username.lower(), username)
        if len(usernames) == MAX_MENTION_USERS:
            break
    return usernames


def get_mention_users(text: str) -> QuerySet[User]:
    return _lookup_users(_mention_names(text).values())


def _lookup_users(usernames: Collection[str]) -> QuerySet[User]:
    if not usernames:
        return User.objects.none()
    return User.objects.filter(
        reduce(
            lambda query, username: query | Q(username=username),
            usernames,
            Q(),
        )
    )


def resolve_mentions(comments: Iterable[Comment]) -> None:
    """Bind each comment's original tokens to local accounts, including on restore."""
    for batch in batched(comments, 500):
        names = [_mention_names(comment.comment) for comment in batch]
        candidates = dict.fromkeys(name for group in names for name in group.values())
        ids = {
            username.lower(): pk
            for chunk in batched(candidates, MAX_MENTION_USERS)
            for username, pk in _lookup_users(chunk).values_list("username", "pk")
        }
        for comment, group in zip(batch, names, strict=True):
            comment.mentions = {key: ids[key] for key in group if key in ids}


def _mention_profiles(ids: Collection[int]) -> dict[int, User]:
    return User.objects.only("username", "full_name").in_bulk(ids) if ids else {}


def with_mention_users[T: (Comment, Change)](items: Iterable[T]) -> list[T]:
    """Load current profiles once per render without caching them across renders."""
    result = list(items)
    ids = {pk for item in result if item.mentions for pk in item.mentions.values()}
    users = _mention_profiles(ids)
    for index, item in enumerate(result):
        if item.mentions:
            prepared = copy(item)
            prepared.mention_users = users
            result[index] = prepared
    return result


def _allowed_url(url: str) -> bool:
    return url.startswith("/user/") or bool(HTTP_URL_RE.match(url))


def _prepare_inline_tokens(tokens: list[Token], state: StateCore) -> list[Token]:
    renderer = cast("RendererHTML", state.md.renderer)
    prepared: list[Token] = []
    links: list[tuple[Token, int]] = []
    for token in tokens:
        if token.type == "link_open":
            links.append((token, len(prepared)))
        elif token.type == "link_close":
            opening, start = links.pop()
            href = str(opening.attrs.get("href", ""))
            if title := state.env.get("mention_titles", {}).get(href):
                opening.attrSet("title", title)
            is_autolink = opening.markup == "autolink"
            if not _allowed_url(href) and not (
                is_autolink and EMAIL_AUTOLINK_RE.fullmatch(href)
            ):
                label = renderer.renderInlineAsText(
                    prepared[start + 1 :], state.md.options, state.env
                )
                prepared[start:] = [Token("text", "", 0, content=label)]
                continue
            opening.attrs = {"rel": "ugc", "target": "_blank", **opening.attrs}
            if href.startswith("/user/"):
                # Keep the leading @ beside the username in right-to-left text.
                prepared.insert(start, Token("bdi_open", "bdi", 1))
                prepared.extend((token, Token("bdi_close", "bdi", -1)))
                continue
        elif token.type == "image":
            src = str(token.attrs.get("src", ""))
            if not _allowed_url(src):
                label = renderer.renderInlineAsText(
                    token.children, state.md.options, state.env
                )
                token = Token("text", "", 0, content=label)
        prepared.append(token)
    return prepared


def _prepare_rendering(state: StateCore) -> None:
    for token in state.tokens:
        if token.type == "inline" and token.children:
            token.children = _prepare_inline_tokens(token.children, state)
        elif token.type in {"th_open", "td_open"}:
            style = str(token.attrs.pop("style", ""))
            token.attrSet("align", style.removeprefix("text-align:") or "left")


def _get_parser() -> MarkdownIt:
    # Rule caches are initialized lazily by markdown-it-py.
    parser: MarkdownIt | None = getattr(_parsers, "markdown", None)
    if parser is None:
        parser = MarkdownIt("js-default", {"linkify": True})
        linkify = parser.linkify
        if linkify is None:
            msg = "Markdown rendering requires linkify-it-py."
            raise ImproperlyConfigured(msg)
        linkify.set({"fuzzy_link": False, "fuzzy_email": False, "fuzzy_ip": False})
        for scheme in ("ftp:", "mailto:", "//"):
            linkify.add(scheme, None)
        parser.core.ruler.after("text_join", "prepare_rendering", _prepare_rendering)
        _parsers.markdown = parser
    return parser


def render_markdown(
    text: str,
    *,
    viewer: User | AnonymousUser | None = None,
    mentions: dict[str, int] | None = None,
    mention_users: dict[int, User] | None = None,
) -> str:
    """Render Markdown to HTML with viewer-specific user mentions."""
    original_text = text
    if mentions is None:
        users = {u.username.lower(): u for u in get_mention_users(text)}
    else:
        if mention_users is None:
            mention_users = _mention_profiles(mentions.values())
        users = {
            key: mention_users[pk]
            for key, pk in mentions.items()
            if pk in mention_users
        }
    parts = MENTION_RE.split(text)
    mention_titles: dict[str, str] = {}
    linked_mentions = 0
    for pos, part in enumerate(parts):
        if not part.startswith("@") or linked_mentions >= MAX_MENTION_LINKS:
            continue
        user = users.get(part[1:].lower())
        # Formatting would disclose the account even without a profile link.
        if user is not None and can_view_profile(viewer, user):
            url = user.get_absolute_url()
            mention_titles[url] = user.get_visible_name()
            parts[pos] = f"**[{part}]({url})**"
            linked_mentions += 1
    text = "".join(parts)
    try:
        rendered = _get_parser().render(text, env={"mention_titles": mention_titles})
        # ruff: ignore[suspicious-mark-safe-usage]
        return mark_safe(rendered)
    except Exception:
        report_error("Markdown rendering failed")
        # ruff: ignore[suspicious-mark-safe-usage]
        return mark_safe(linebreaks(original_text, autoescape=True))
