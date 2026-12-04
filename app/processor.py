"""
Video inspection and conditional FFmpeg processing module.

Design principles:
1. NEVER degrade video quality unnecessarily:
   - If the video is already H.264 (`avc1`/`h264`) inside `.mp4` and fits under Telegram's 50 MB limit,
     we keep the original video stream (`-c copy` with `+faststart`) — zero quality loss!
2. Preserve 9:16 vertical aspect ratio, exact width/height, and rotation metadata for Telegram mobile player.
3. Transcode ONLY when necessary:
   - Non-Telegram-friendly codec (e.g., HEVC/H.265 `hev1`/`hvc1`, VP9, AV1, which break inline playback on some clients)
   - Non-MP4 container
   - File exceeds Telegram Bot API's 50 MB limit (target bitrate calculated dynamically from duration)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from app.utils.ffmpeg_locator import get_ffmpeg_path, get_ffprobe_path

logger = logging.getLogger(__name__)


class VideoProcessingError(Exception):
    """Raised when video validation or FFmpeg processing fails."""

    def __init__(self, user_message: str, technical_details: str = "") -> None:
        super().__init__(technical_details or user_message)
        self.user_message = user_message
        self.technical_details = technical_details or user_message


@dataclass
class PreparedVideo:
    file_path: Path
    width: int | None
    height: int | None
    duration: int | None
    was_transcoded: bool


@dataclass
class _ProbeInfo:
    video_codec: str = ""
    audio_codec: str = ""
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    rotation: int = 0


class VideoProcessor:
    """Validates format/size and conditionally remuxes or transcodes for Telegram."""

    def __init__(self, max_size_bytes: int, timeout_sec: int = 180) -> None:
        self._max_size_bytes = max_size_bytes
        self._timeout_sec = timeout_sec

    async def inspect(self, file_path: Path) -> _ProbeInfo:
        """Inspect video codec, dimensions, rotation, and duration via ffprobe or ffmpeg -i."""
        ffprobe = get_ffprobe_path()
        if ffprobe:
            return await self._inspect_with_ffprobe(ffprobe, file_path)

        ffmpeg = get_ffmpeg_path()
        if ffmpeg:
            return await self._inspect_with_ffmpeg(ffmpeg, file_path)

        return _ProbeInfo()

    async def _inspect_with_ffprobe(self, ffprobe: str, file_path: Path) -> _ProbeInfo:
        proc = await asyncio.create_subprocess_exec(
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0 or not stdout:
            return _ProbeInfo()

        try:
            data = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return _ProbeInfo()

        info = _ProbeInfo()
        fmt = data.get("format") or {}
        if fmt.get("duration"):
            try:
                info.duration = float(fmt["duration"])
            except (TypeError, ValueError):
                pass

        for stream in data.get("streams") or []:
            codec_type = stream.get("codec_type")
            if codec_type == "video" and not info.video_codec:
                info.video_codec = (stream.get("codec_name") or "").lower()
                info.width = stream.get("width")
                info.height = stream.get("height")
                if info.duration is None and stream.get("duration"):
                    try:
                        info.duration = float(stream["duration"])
                    except (TypeError, ValueError):
                        pass

                # Check rotation tags/side_data (for vertical 9:16 videos with rotation metadata)
                tags = stream.get("tags") or {}
                if "rotate" in tags:
                    try:
                        info.rotation = int(tags["rotate"]) % 360
                    except (TypeError, ValueError):
                        pass
                for sd in stream.get("side_data_list") or []:
                    if "rotation" in sd:
                        try:
                            info.rotation = abs(int(float(sd["rotation"]))) % 360
                        except (TypeError, ValueError):
                            pass

            elif codec_type == "audio" and not info.audio_codec:
                info.audio_codec = (stream.get("codec_name") or "").lower()

        if info.rotation in (90, 270) and info.width and info.height:
            info.width, info.height = info.height, info.width

        return info

    async def _inspect_with_ffmpeg(self, ffmpeg: str, file_path: Path) -> _ProbeInfo:
        """Fallback stream parser using `ffmpeg -i` stderr when ffprobe is not installed."""
        proc = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-hide_banner",
            "-i",
            str(file_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        text = stderr.decode("utf-8", errors="replace")

        info = _ProbeInfo()

        dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
        if dur_match:
            h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
            info.duration = h * 3600 + m * 60 + s

        vid_match = re.search(r"Stream #\d+:\d+.*?: Video:\s*([a-zA-Z0-9_]+).*?,\s*(\d{2,5})x(\d{2,5})", text)
        if vid_match:
            info.video_codec = vid_match.group(1).lower()
            info.width = int(vid_match.group(2))
            info.height = int(vid_match.group(3))

        aud_match = re.search(r"Stream #\d+:\d+.*?: Audio:\s*([a-zA-Z0-9_]+)", text)
        if aud_match:
            info.audio_codec = aud_match.group(1).lower()

        rot_match = re.search(r"rotate\s*:\s*(-?\d+)", text) or re.search(
            r"rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees", text
        )
        if rot_match:
            info.rotation = abs(int(float(rot_match.group(1)))) % 360
            if info.rotation in (90, 270) and info.width and info.height:
                info.width, info.height = info.height, info.width

        return info

    async def prepare(
        self,
        input_path: Path,
        fallback_width: int | None = None,
        fallback_height: int | None = None,
        fallback_duration: float | None = None,
    ) -> PreparedVideo:
        """
        Validate video format & size and prepare a Telegram-ready MP4.
        Preserves original stream without re-encoding whenever possible.
        """
        if not input_path.exists() or input_path.stat().st_size == 0:
            raise VideoProcessingError("Скачанный видеофайл пуст или повреждён.")

        file_size = input_path.stat().st_size
        probe = await self.inspect(input_path)

        width = probe.width or fallback_width
        height = probe.height or fallback_height
        duration_float = probe.duration if probe.duration is not None else fallback_duration
        duration_int = int(round(duration_float)) if duration_float else None

        ffmpeg = get_ffmpeg_path()

        is_mp4 = input_path.suffix.lower() == ".mp4"
        # Empty codec means probe wasn't available; assume h264 if already mp4
        is_h264 = probe.video_codec in ("h264", "avc1", "")
        is_aac_or_empty = probe.audio_codec in ("aac", "mp3", "")
        size_ok = file_size <= self._max_size_bytes

        # Case 1: Already compatible H.264 MP4 within size limit
        if is_h264 and is_aac_or_empty and size_ok:
            if not ffmpeg:
                return PreparedVideo(
                    file_path=input_path,
                    width=width,
                    height=height,
                    duration=duration_int,
                    was_transcoded=False,
                )

            # Lossless remux with +faststart so Telegram starts streaming immediately without re-encoding
            remux_path = input_path.with_name(f"{input_path.stem}_faststart.mp4")
            ok = await self._run_ffmpeg(
                ffmpeg,
                [
                    "-y",
                    "-i",
                    str(input_path),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(remux_path),
                ],
            )
            if ok and remux_path.exists() and 0 < remux_path.stat().st_size <= self._max_size_bytes:
                return PreparedVideo(
                    file_path=remux_path,
                    width=width,
                    height=height,
                    duration=duration_int,
                    was_transcoded=False,
                )
            if is_mp4:
                return PreparedVideo(
                    file_path=input_path,
                    width=width,
                    height=height,
                    duration=duration_int,
                    was_transcoded=False,
                )

        # Case 2: Needs transcoding (HEVC/AV1/VP9 codec, non-MP4 container, or > 50 MB)
        if not ffmpeg:
            if not size_ok:
                size_mb = file_size / (1024 * 1024)
                raise VideoProcessingError(
                    f"Видео весит {size_mb:.1f} МБ (лимит Telegram Bot API — 50 МБ), "
                    "а FFmpeg для сжатия недоступен."
                )
            return PreparedVideo(
                file_path=input_path,
                width=width,
                height=height,
                duration=duration_int,
                was_transcoded=False,
            )

        transcoded_path = input_path.with_name(f"{input_path.stem}_tg.mp4")
        args = ["-y", "-i", str(input_path)]

        # Ensure even dimensions required by yuv420p while keeping 9:16 vertical proportions intact
        vf_filters = ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]

        if not size_ok and duration_float and duration_float > 0:
            # Calculate target bitrate to fit safely inside max_size_bytes
            target_total_bits = int(self._max_size_bytes * 8 * 0.92)
            audio_bps = 128_000
            video_bps = int((target_total_bits / duration_float) - audio_bps)

            if video_bps < 180_000:
                raise VideoProcessingError(
                    "Видео слишком длинное и тяжёлое для отправки через стандартный Telegram Bot API "
                    "(лимит 50 МБ без критической потери качества превышен)."
                )

            # Cap resolution to 1080p height if downscaling is needed for very large files
            if height and height > 1920:
                vf_filters.insert(0, "scale=-2:1920")

            args.extend(
                [
                    "-vf",
                    ",".join(vf_filters),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-b:v",
                    str(video_bps),
                    "-maxrate",
                    str(int(video_bps * 1.15)),
                    "-bufsize",
                    str(int(video_bps * 2)),
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-movflags",
                    "+faststart",
                    str(transcoded_path),
                ]
            )
        else:
            # High-quality codec conversion (CRF 20 preserves visual quality for HEVC -> H.264)
            args.extend(
                [
                    "-vf",
                    ",".join(vf_filters),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "20",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-movflags",
                    "+faststart",
                    str(transcoded_path),
                ]
            )

        logger.info(
            "Transcoding video %s (codec=%s, size=%d bytes) for Telegram compatibility",
            input_path.name,
            probe.video_codec,
            file_size,
        )
        ok = await self._run_ffmpeg(ffmpeg, args)
        if not ok or not transcoded_path.exists() or transcoded_path.stat().st_size == 0:
            raise VideoProcessingError("Не удалось обработать видеофайл через FFmpeg.")

        final_size = transcoded_path.stat().st_size
        if final_size > self._max_size_bytes:
            size_mb = final_size / (1024 * 1024)
            raise VideoProcessingError(
                f"Даже после сжатия размер видео составляет {size_mb:.1f} МБ, "
                "что превышает лимит Telegram Bot API (50 МБ)."
            )

        new_probe = await self.inspect(transcoded_path)
        return PreparedVideo(
            file_path=transcoded_path,
            width=new_probe.width or width,
            height=new_probe.height or height,
            duration=int(round(new_probe.duration)) if new_probe.duration else duration_int,
            was_transcoded=True,
        )

    async def _run_ffmpeg(self, ffmpeg_bin: str, args: list[str]) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=self._timeout_sec)
            if proc.returncode != 0:
                logger.warning(
                    "FFmpeg exited with code %s: %s",
                    proc.returncode,
                    stderr.decode("utf-8", errors="replace").strip(),
                )
                return False
            return True
        except asyncio.TimeoutError:
            logger.error("FFmpeg timed out after %d seconds", self._timeout_sec)
            return False
        except Exception as exc:
            logger.exception("Unexpected error running FFmpeg: %s", exc)
            return False
