"""
Caption formatting helper for Telegram channel posts.

Supports editable template placeholders configured from the bot's admin panel (`/admin`):
- `{author}`          -> `@lolopopsel` (TikTok creator handle with `@`)
- `{author_raw}`      -> `lolopopsel` (handle without `@`)
- `{channel}`         -> `@tikitokirussia` (target Telegram channel username with `@`, or empty if private)
- `{channel_raw}`     -> `tikitokirussia` (channel username without `@`)
- `{description}`     -> original TikTok video caption/title
- `{url}`             -> canonical TikTok URL

Default template (`{author}\n\n#tiktok{channel}`) produces the exact clean layout:
    @lolopopsel

    #tiktok@tikitokirussia
"""

from __future__ import annotations

import re

from app.downloaders.base import VideoMetadata

_URL_HANDLE_RE = re.compile(r"tiktok\.com/@([A-Za-z0-9_.-]+)", re.IGNORECASE)


def extract_author_handle(metadata: VideoMetadata, fallback_url: str = "") -> str:
    """
    Extract clean TikTok @handle (e.g. 'lolopopsel').
    Prefers unique handle from canonical URL `/@handle/video/...`, then metadata.author.
    """
    for candidate_url in (metadata.canonical_url, fallback_url):
        if candidate_url:
            match = _URL_HANDLE_RE.search(candidate_url)
            if match:
                return match.group(1).strip().lstrip("@")

    raw_author = (metadata.author or "").strip().lstrip("@")
    return raw_author


class _SafeTemplateDict(dict[str, str]):
    def __missing__(self, key: str) -> str:
        # Leave unknown braces untouched instead of crashing with KeyError
        return "{" + key + "}"


def render_post_caption(
    *,
    template: str,
    metadata: VideoMetadata,
    channel_username: str = "",
    fallback_url: str = "",
) -> str | None:
    """Render post caption from admin template and TikTok video metadata."""
    if not template or not template.strip():
        return None

    author_raw = extract_author_handle(metadata, fallback_url=fallback_url)
    author_at = f"@{author_raw}" if author_raw else ""

    chan_raw = (channel_username or "").strip().lstrip("@")
    chan_at = f"@{chan_raw}" if chan_raw else ""

    desc = (metadata.description or metadata.title or "").strip()
    canonical_url = (metadata.canonical_url or fallback_url or "").strip()

    values = _SafeTemplateDict(
        author=author_at,
        author_raw=author_raw,
        channel=chan_at,
        channel_raw=chan_raw,
        description=desc,
        title=(metadata.title or "").strip(),
        url=canonical_url,
    )

    try:
        rendered = template.format_map(values)
    except Exception:
        # Fallback simple replacement if admin entered unmatched single `{` or `}`
        rendered = template
        for k, v in values.items():
            rendered = rendered.replace("{" + k + "}", v)

    # Tidy trailing whitespace on lines and collapse excessive 3+ blank lines
    lines = [line.rstrip() for line in rendered.splitlines()]
    cleaned = "\n".join(lines).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned or None
