"""
FFmpeg / FFprobe binary discovery helper.

Prefers system `ffmpeg` / `ffprobe` (installed via apt in Docker or VPS),
and falls back to bundled `imageio_ffmpeg` binary automatically on shared PaaS
hosts (such as Bothost Python containers) if system ffmpeg is absent.
"""

from __future__ import annotations

import shutil
from functools import lru_cache


@lru_cache(maxsize=1)
def get_ffmpeg_path() -> str | None:
    """Return path to ffmpeg executable, or None if completely unavailable."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg  # type: ignore[import-untyped]

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


@lru_cache(maxsize=1)
def get_ffprobe_path() -> str | None:
    """Return path to ffprobe executable if available."""
    return shutil.which("ffprobe")
