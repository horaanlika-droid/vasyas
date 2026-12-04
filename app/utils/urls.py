"""
TikTok URL recognition, extraction, validation, and normalization.

Supports:
- Standard TikTok URLs: https://www.tiktok.com/@username/video/7123456789012345678
- Mobile TikTok URLs: https://m.tiktok.com/v/7123456789012345678.html
- Short URLs: https://vm.tiktok.com/ZMxxxxxxx/
- Short URLs: https://vt.tiktok.com/ZSxxxxxxx/
- Share links inside arbitrary message text (even without http:// scheme, e.g. vm.tiktok.com/...)
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, urlunparse

ALLOWED_TIKTOK_HOSTS = {
    "tiktok.com",
    "www.tiktok.com",
    "m.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
}

# Match TikTok URLs inside arbitrary text (with or without explicit https://),
# anchored so lookalike domains such as evil-tiktok.com or sub.tiktok.com are NOT matched as substrings.
_TIKTOK_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:https?://)?(?:(?:www|m|vm|vt)\.)?tiktok\.com/[^\s<>\"'()]+",
    re.IGNORECASE,
)

# Extract numeric video ID from resolved/canonical TikTok URLs
_VIDEO_ID_RE = re.compile(
    r"(?:/video/|/v/|/embed/v2/|item_id=)(\d{15,25})",
    re.IGNORECASE,
)

# Short link path validation (/ZMxxxx, /ZSxxxx, /t/xxxx)
_SHORT_PATH_RE = re.compile(r"^/(?:t/)?[A-Za-z0-9_-]{5,32}/?$")

# Canonical user video or generic @user/video/id path
_STANDARD_PATH_RE = re.compile(
    r"^/(?:@[A-Za-z0-9_.-]+/video/\d{15,25}|v/\d{15,25}(?:\.html)?|t/[A-Za-z0-9_-]{5,32}|[A-Za-z0-9_-]{5,32})/?$",
    re.IGNORECASE,
)


def extract_tiktok_urls(text: str | None) -> list[str]:
    """Extract and sanitize all candidate TikTok URLs from a message string."""
    if not text:
        return []

    seen: set[str] = set()
    results: list[str] = []

    for match in _TIKTOK_TEXT_RE.finditer(text):
        raw = match.group(0).rstrip(".,!?;:)]}>\"'")
        normalized = normalize_tiktok_url(raw)
        if normalized and is_valid_tiktok_url(normalized):
            if normalized not in seen:
                seen.add(normalized)
                results.append(normalized)

    return results


def normalize_tiktok_url(url: str) -> str:
    """Ensure https scheme, lowercase host, and strip tracking query parameters where safe."""
    cleaned = url.strip()
    if not cleaned:
        return ""

    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        cleaned = "https://" + cleaned

    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return ""

    host = (parsed.hostname or "").lower()
    if not host:
        return ""

    path = parsed.path or ""
    # Remove trailing slash on video IDs, keep clean path
    if len(path) > 1:
        path = path.rstrip("/")

    # Strip tracking parameters (_t, _r, is_from_webapp, sender_device, etc.)
    # unless item_id is stored in query string
    query = ""
    if "item_id=" in (parsed.query or ""):
        query = parsed.query

    return urlunparse(("https", host, path, "", query, ""))


def is_valid_tiktok_url(url: str) -> bool:
    """Validate that a URL points to a supported TikTok video or short-link route."""
    if not url:
        return False

    try:
        parsed = urlparse(url if "://" in url else f"https://{url}")
    except ValueError:
        return False

    if parsed.scheme not in {"http", "https"}:
        return False

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_TIKTOK_HOSTS:
        return False

    path = parsed.path or ""
    if not path or path == "/":
        return False

    # Reject photo-mode / slideshow links explicitly with clear check later or allow detection
    # Reject profile-only links like https://www.tiktok.com/@username
    if re.match(r"^/@[A-Za-z0-9_.-]+/?$", path):
        return False

    if host in {"vm.tiktok.com", "vt.tiktok.com"}:
        return bool(_SHORT_PATH_RE.match(path))

    if _VIDEO_ID_RE.search(url):
        return True

    if "/photo/" in path.lower():
        # Photo slideshows are recognized as TikTok links so we can give a clear user-friendly message,
        # or reject non-video URLs cleanly
        return True

    return bool(_STANDARD_PATH_RE.match(path))


def extract_video_id_from_url(url: str | None) -> str | None:
    """Extract canonical numeric TikTok video ID if present in URL."""
    if not url:
        return None
    match = _VIDEO_ID_RE.search(url)
    return match.group(1) if match else None
