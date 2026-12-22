"""Rule-based text adaptation for Bluesky."""

from __future__ import annotations

from postbridge.integrations.text_rule.publish_text import (
    BLUESKY_LIMIT as BLUESKY_TEXT_LIMIT,
    adapt_publish_text,
    bluesky_text,
)


def adapt_post_dict(post: dict[str, object]) -> str:
    return adapt_publish_text(post, bluesky_text)
