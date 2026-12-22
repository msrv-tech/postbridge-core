"""Fit a final caption without cutting a URL or splitting a grapheme."""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urlsplit

import regex
from twitter_text import extract_urls_with_indices, parse_tweet

from postbridge.domain.errors import ExternalApiError

BLUESKY_LIMIT = 300
BLUESKY_UTF8_LIMIT = 3000
X_LIMIT = 280
MASTODON_LIMIT = 500
MASTODON_URL_COST = 23

_GRAPHEME = regex.compile(r"\X")
_HTTP_TOKEN = re.compile(r'https?://[^\s<>"`]+', re.IGNORECASE)
_BOUNDARY_PUNCTUATION = frozenset(".,!?;:…'’”)]}")
_FEDIVERSE_MENTION = re.compile(
    r"(?<![\w@/])(@[A-Za-z0-9_]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?![\w@:/])"
)


def _urls(text: str, *, bare: bool) -> list[tuple[int, int]]:
    return sorted(tuple(item["indices"]) for item in extract_urls_with_indices(
        text, extract_urls_without_protocol=bare
    ))


def _required_spans(text: str, link: str) -> list[tuple[int, int]]:
    return [(match.start(), match.start() + len(link)) for match in _HTTP_TOKEN.finditer(text)
            if match.group().startswith(link) and set(match.group()[len(link):]) <= _BOUNDARY_PUNCTUATION]


def _usable_link(link: str) -> bool:
    if not _HTTP_TOKEN.fullmatch(link) or any(ord(char) < 33 or ord(char) == 127 for char in link):
        return False
    try:
        split = urlsplit(link)
        return bool(split.hostname and split.username is None and split.password is None
                    and "\\" not in link and (split.port is None or split.port > 0))
    except ValueError:
        return False


def _prefix_boundaries(text: str) -> list[int]:
    # The conservative HTTP token scan additionally protects URLs on hosts
    # outside twitter-text's suffix list, and partially malformed URL tokens.
    spans = sorted(_urls(text, bare=True) + [
        (match.start(), match.end()) for match in _HTTP_TOKEN.finditer(text)
    ])
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    boundaries = [0]
    span = 0
    for match in _GRAPHEME.finditer(text):
        end = match.end()
        while span < len(merged) and merged[span][1] <= end:
            span += 1
        if span == len(merged) or end <= merged[span][0]:
            boundaries.append(end)
    return boundaries


def _compose(text: str, link: str | None, fits: Callable[[str], bool], source: str) -> str:
    body = (text or "").strip()
    link = (link or "").strip()
    if link and (not _usable_link(link) or not fits(link)):
        raise ExternalApiError(
            code=f"EXTERNAL_API_{source.upper()}_TEXT_LINK_INVALID",
            message="The required article link cannot be used within this destination's text limit.",
            source=source, retryable=False,
            details={"publication_outcome": "not_sent"},
        )
    required_spans = _required_spans(body, link) if link else []
    if fits(body) and (not link or len(required_spans) == 1):
        return body or " "
    for start, end in reversed(required_spans):
        body = body[:start] + body[end:]
    body = body.strip()

    def assemble(prefix: str) -> str:
        return "\n\n".join(filter(None, (prefix, link)))

    if fits(assemble(body)):
        return assemble(body) or " "

    ends = _prefix_boundaries(body)
    lower, upper = 0, len(ends) - 1
    best = link
    while lower <= upper:
        middle = (lower + upper) // 2
        prefix = body[:ends[middle]].rstrip()
        # Isolate the ellipsis from any complete URL at the end of the prefix.
        candidate = assemble(prefix + " …" if prefix else "")
        if fits(candidate):
            best, lower = candidate, middle + 1
        else:
            upper = middle - 1
    if best:
        return best
    raise ExternalApiError(
        code=f"EXTERNAL_API_{source.upper()}_TEXT_LIMIT",
        message="No complete text or URL fits this destination's text limit.",
        source=source, retryable=False,
        details={"publication_outcome": "not_sent"},
    )


def bluesky_text(text: str, link: str | None = None) -> str:
    return _compose(text, link, lambda value: len(value.encode("utf-8")) <= BLUESKY_UTF8_LIMIT
                    and len(_GRAPHEME.findall(value)) <= BLUESKY_LIMIT, "bluesky")


def x_text(text: str, link: str | None = None) -> str:
    return _compose(text, link, lambda value: not value.strip() or parse_tweet(value).valid, "x")


def mastodon_length(text: str, url_cost: int) -> int:
    urls = _urls(text, bare=False)
    mentions = [(match.start(), match.end(), match.group(1)) for match in _FEDIVERSE_MENTION.finditer(text)
                if len(match.group(2)) <= 253 and all(
                    match.end() <= start or match.start() >= end for start, end in urls
                )]
    entities = sorted([(start, end, len(name)) for start, end, name in mentions]
                      + [(start, end, url_cost) for start, end in urls])
    length, cursor = 0, 0
    for start, end, units in entities:
        length += len(_GRAPHEME.findall(text[cursor:start])) + units
        cursor = end
    return length + len(_GRAPHEME.findall(text[cursor:]))


def mastodon_text(text: str, link: str | None = None, *, limit: int = MASTODON_LIMIT,
                  url_cost: int = MASTODON_URL_COST) -> str:
    return _compose(text, link, lambda value: mastodon_length(value, url_cost) <= limit, "mastodon")


FORMATTERS = {"bluesky": bluesky_text, "x": x_text, "mastodon": mastodon_text}

def adapt_publish_text(post: dict[str, object], formatter: Callable[[str, str | None], str]) -> str:
    text = str(post.get("text") or "").strip()
    link = post.get("link_url")
    if not text and not link:
        return ""
    try:
        return formatter(text, link if isinstance(link, str) else None)
    except ExternalApiError:
        # Keep the draft for the destination-specific pre-dispatch decision.
        return text
