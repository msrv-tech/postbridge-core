"""Rule-based text adaptation for Mastodon."""

from __future__ import annotations

from postbridge.integrations.text_rule.publish_text import (
    MASTODON_LIMIT as MASTODON_TEXT_LIMIT,
    adapt_publish_text,
    mastodon_text,
)


def adapt_post_dict(post: dict[str, object]) -> str:
    return adapt_publish_text(post, mastodon_text)
