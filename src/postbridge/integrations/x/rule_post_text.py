"""Rule-based text adaptation for X."""

from __future__ import annotations

from postbridge.integrations.text_rule.publish_text import (
    X_LIMIT as X_TEXT_LIMIT,
    adapt_publish_text,
    x_text,
)


def adapt_post_dict(post: dict[str, object]) -> str:
    return adapt_publish_text(post, x_text)
