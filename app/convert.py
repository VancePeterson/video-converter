"""Format catalogue, media probing, and ffmpeg command construction.

Every ffmpeg invocation is built as an argument list and executed with
exec (never a shell), so filenames and user-supplied values are never
parsed as shell syntax.
"""
from __future__ import annotations

import asyncio
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config


# --------------------------------------------------------------------------
# Format catalogue
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Format:
    key: str
    label: str
    extension: str
    kind: str                 # "video" or "audio"
    video_codec: str | None   # encoder used when a re-encode is required
    audio_codec: str | None
    note: str = ""
    # Codecs that may be stream-copied straight into this container.
    copyable_video: tuple[str, ...] = ()
    copyable_audio: tuple[str, ...] = ()


FORMATS: dict[str, Format] = {
    f.key: f
    for f in [
        Format(
            key="mp4", label="MP4", extension="mp4", kind="video",
            video_codec="libx264", audio_codec="aac",
            note="Plays everywhere. The safe default.",
            copyable_video=("h264", "hevc", "mpeg4", "av1"),
            copyable_audio=("aac", "mp3", "ac3", "eac3"),
        ),
        Format(
            key="mov", label="MOV", extension="mov", kind="video",
            video_codec="libx264", audio_codec="aac",
            note="Apple QuickTime container.",
            copyable_video=("h264", "hevc", "prores", "mpeg4"),
            copyable_audio=("aac", "mp3", "pcm_s16le", "pcm_s24le"),
        ),
        Format(
            key="mkv", label="MKV", extension="mkv", kind="video",
            video_codec="libx264", audio_codec="aac",
            note="Accepts almost any codec without re-encoding.",
            copyable_video=("h264", "hevc", "vp8", "vp9", "av1", "mpeg4", "prores"),
            copyable_audio=("aac", "mp3", "opus", "vorbis", "flac", "ac3", "eac3"),
        ),
        Format(
            key="webm", label="WebM", extension="webm", kind="video",
            video_codec="libvpx-vp9", audio_codec="libopus",
            note="Open format for the web. Slow to encode.",
            copyable_video=("vp8", "vp9", "av1"),
            copyable_audio=("opus", "vorbis"),
        ),
        Format(
            key="avi", label="AVI", extension="avi", kind="video",
            video_codec="libx264", audio_codec="libmp3lame",
            note="Legacy container, for old software.",
        ),
        Format(
            key="gif", label="Animated GIF", extension="gif", kind="video",
            video_codec="gif", audio_codec=None,
            note="No audio. Keep clips short.",
        ),
        Format(
            key="mp3", label="MP3", extension="mp3", kind="audio",
            video_codec=None, audio_codec="libmp3lame",
            note="Universally supported audio.",
            copyable_audio=("mp3",),
        ),
        Format(
            key="m4a", label="M4A (AAC)", extension="m4a", kind="audio",
            video_codec=None, audio_codec="aac",
            note="Apple-friendly audio.",
            copyable_audio=("aac",),
        ),
        Format(
            key="wav", label="WAV", extension="wav", kind="audio",
            video_codec=None, audio_codec="pcm_s16le",
            note="Uncompressed. Large files.",
        ),
        Format(
            key="flac", label="FLAC", extension="flac", kind="audio",
            video_codec=None, audio_codec="flac",
            note="Lossless compression.",
            copyable_audio=("flac",),
        ),
        Format(
            key="opus", label="Opus", extension="opus", kind="audio",
            video_codec=None, audio_codec="libopus",
            note="Best quality per byte.",
            copyable_audio=("opus",),
        ),
    ]
}

# Container extensions we are willing to read.
ACCEPTED_INPUT_EXTENSIONS = {
    ".mov", ".mp4", ".m4v", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mpg",
    ".mpeg", ".m2ts", ".mts", ".ts", ".3gp", ".ogv", ".mxf", ".mp3", ".m4a",
    ".wav", ".flac", ".aac", ".ogg", ".opus", ".wma", ".aiff", ".aif",
}

# CRF values per quality tier, by encoder family. Lower is better quality
# and a bigger file. "same" is the visually transparent end of the useful
# range: a re-encode at this setting is not bit-identical to the source,
# but the difference is below what the eye picks up at normal viewing
# distance. True lossless (CRF 0) is deliberately not offered, because it
# produces files several times larger than the original for no visible
# gain. When the streams can simply be copied, none of this applies and
# the output is bit-identical regardless of the tier chosen.
_QUALITY = {
    "same":     {"libx264": "16", "libvpx-vp9": "24"},
    "high":     {"libx264": "18", "libvpx-vp9": "28"},
    "balanced": {"libx264": "22", "libvpx-vp9": "32"},
    "small":    {"libx264": "28", "libvpx-vp9": "37"},
}

# Fallback audio bitrates, used when the tier names a fixed figure or when
# ffprobe could not tell us what the source was.
_AUDIO_BITRATE = {"same": "256k", "high": "256k", "balanced": "192k", "small": "128k"}

# Bounds for a bitrate matched to the source, so a pathological input
# cannot ask for something absurd.
_MATCHED_AUDIO_MIN = 64_000
_MATCHED_AUDIO_MAX = 320_000


def _audio_bitrate_for(quality: str, info: "MediaInfo") -> str:
    """Pick an audio bitrate, matching the source when asked to.

    On the "same" tier we re-encode at whatever the original was rather
    than imposing a house figure, so a 128 kbps source is not inflated to
    256 kbps and a 320 kbps one is not quietly cut down.
    """
    if quality == "same" and info.audio_bitrate:
        clamped = max(_MATCHED_AUDIO_MIN, min(info.audio_bitrate, _MATCHED_AUDIO_MAX))
        return f"{round(clamped / 1000)}k"
    return _AUDIO_BITRATE[quality]

QUALITIES = tuple(_QUALITY.keys())


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------

@dataclass
class MediaInfo:
    duration: float = 0.0
    video_codec: str | None = None
    audio_codec: str | None = None
    width: int = 0
    height: int = 0
    fps: float = 0.0
    container: str = ""
    audio_bitrate: int = 0   # bits/sec, 0 when ffprobe does not report it
    video_bitrate: int = 0

    @property
    def has_video(self) -> bool:
        return self.video_codec is not None

    @property
    def has_audio(self) -> bool:
        return self.audio_codec is not None


class ProbeError(RuntimeError):
    """Raised when ffprobe cannot make sense of a file."""


def scrub_paths(text: str) -> str:
    """Remove server-side paths from a message bound for the browser.

    ffmpeg and ffprobe name the file they were given, which is an internal
    path under the data directory. That is of no use to the user and should
    not be published.
    """
    if not text:
        return text
    cleaned = re.sub(
        re.escape(str(config.DATA_DIR)) + r"[^\s:]*",
        "the file",
        text,
    )
    # Catch any other absolute path that slipped through.
    cleaned = re.sub(r"(?:/[\w.\-]+){2,}\.\w+", "the file", cleaned)
    return cleaned.strip()


def _parse_bitrate(raw: Any) -> int:
    """ffprobe reports bit_rate as a string, or omits it entirely."""
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _parse_fps(value: str | None) -> float:
    if not value or "/" not in value:
        return 0.0
    num, _, den = value.partition("/")
    try:
        n, d = float(num), float(den)
    except ValueError:
        return 0.0
    return n / d if d else 0.0


async def probe(path: Path) -> MediaInfo:
    """Read stream metadata with ffprobe."""
    args = [
        config.FFPROBE, "-v", "error",
        "-show_entries", "format=duration,format_name",
        "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,bit_rate",
        "-of", "json", str(path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()
        raise ProbeError(scrub_paths(detail[-1]) if detail else "ffprobe failed")

    try:
        data: dict[str, Any] = json.loads(out or b"{}")
    except json.JSONDecodeError as exc:
        raise ProbeError("could not parse ffprobe output") from exc

    info = MediaInfo()
    fmt = data.get("format") or {}
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    info.container = fmt.get("format_name", "")

    for stream in data.get("streams") or []:
        kind = stream.get("codec_type")
        if kind == "video" and info.video_codec is None:
            # Cover art inside an audio file shows up as a video stream.
            if stream.get("avg_frame_rate") in ("0/0", None) and not stream.get("width"):
                continue
            info.video_codec = stream.get("codec_name")
            info.width = int(stream.get("width") or 0)
            info.height = int(stream.get("height") or 0)
            info.fps = _parse_fps(stream.get("avg_frame_rate"))
            info.video_bitrate = _parse_bitrate(stream.get("bit_rate"))
        elif kind == "audio" and info.audio_codec is None:
            info.audio_codec = stream.get("codec_name")
            info.audio_bitrate = _parse_bitrate(stream.get("bit_rate"))

    if info.video_codec is None and info.audio_codec is None:
        raise ProbeError("no audio or video streams found")
    return info


# --------------------------------------------------------------------------
# Plan construction
# --------------------------------------------------------------------------

@dataclass
class Plan:
    args: list[str]
    summary: str
    remux_only: bool = False
    total_duration: float = 0.0
    extra_passes: list[list[str]] = field(default_factory=list)

    @property
    def command_preview(self) -> str:
        return " ".join(shlex.quote(a) for a in self.args)


def build_plan(
    src: Path,
    dst: Path,
    target: Format,
    info: MediaInfo,
    *,
    quality: str = "same",
    keep_codecs: bool = True,
    max_height: int | None = None,
    strip_audio: bool = False,
) -> Plan:
    """Decide how to get from `info` to `target`, favouring a stream copy.

    `keep_codecs` permits a direct remux when the source codecs are already
    legal in the destination container, which is the common MOV -> MP4 case
    and finishes in seconds instead of minutes.
    """
    if quality not in _QUALITY:
        quality = "same"

    args: list[str] = [
        config.FFMPEG, "-hide_banner", "-nostdin", "-y",
        "-i", str(src),
    ]
    if config.FFMPEG_THREADS:
        args += ["-threads", str(config.FFMPEG_THREADS)]

    want_audio = bool(target.audio_codec) and info.has_audio and not strip_audio
    needs_scale = bool(max_height and info.height and info.height > max_height)

    # ---- audio-only outputs -------------------------------------------
    if target.kind == "audio":
        if not info.has_audio:
            raise ValueError("The source file has no audio track to extract.")
        args += ["-vn", "-map", "0:a:0"]
        if keep_codecs and info.audio_codec in target.copyable_audio:
            args += ["-c:a", "copy"]
            summary = f"Copying the {info.audio_codec} audio track into {target.label}."
            remux = True
        else:
            args += ["-c:a", target.audio_codec]
            if target.audio_codec not in ("pcm_s16le", "flac"):
                args += ["-b:a", _audio_bitrate_for(quality, info)]
            summary = f"Encoding audio to {target.label}."
            remux = False
        args.append(str(dst))
        return Plan(args, summary, remux, info.duration)

    # ---- animated GIF --------------------------------------------------
    if target.key == "gif":
        if not info.has_video:
            raise ValueError("The source file has no video track to turn into a GIF.")
        if info.duration > config.MAX_GIF_SECONDS:
            raise ValueError(
                f"That clip is {info.duration / 60:.1f} minutes long. GIFs are "
                f"limited to {config.MAX_GIF_SECONDS} seconds, because building "
                "one needs memory in proportion to its length and the result "
                "would be enormous. Trim the clip, or pick MP4 or WebM instead."
            )
        height = min(max_height or 480, info.height or 480)
        fps = 12 if quality == "small" else (15 if quality == "balanced" else 20)
        # "same" and "high" both land on 20.
        vf = (
            f"fps={fps},scale=-2:{height}:flags=lanczos,"
            "split[s0][s1];[s0]palettegen=stats_mode=diff[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=3"
        )
        args += ["-an", "-vf", vf, "-loop", "0", str(dst)]
        return Plan(args, f"Rendering a {height}p GIF at {fps} fps.", False, info.duration)

    # ---- video outputs -------------------------------------------------
    if not info.has_video:
        raise ValueError(
            f"The source has no video track. Pick an audio format instead of {target.label}."
        )

    can_copy_video = (
        keep_codecs
        and not needs_scale
        and info.video_codec in target.copyable_video
    )
    can_copy_audio = (
        not want_audio
        or (keep_codecs and info.audio_codec in target.copyable_audio)
    )

    args += ["-map", "0:v:0"]
    if want_audio:
        args += ["-map", "0:a:0"]

    notes: list[str] = []

    if can_copy_video:
        args += ["-c:v", "copy"]
        notes.append(f"copying the {info.video_codec} video stream untouched")
    else:
        args += ["-c:v", target.video_codec]
        if target.video_codec == "libx264":
            args += [
                "-crf", _QUALITY[quality]["libx264"],
                "-preset", {"small": "veryfast", "same": "slow"}.get(quality, "medium"),
                "-pix_fmt", "yuv420p",
            ]
        elif target.video_codec == "libvpx-vp9":
            args += [
                "-crf", _QUALITY[quality]["libvpx-vp9"],
                "-b:v", "0", "-row-mt", "1", "-pix_fmt", "yuv420p",
            ]
        if needs_scale:
            args += ["-vf", f"scale=-2:{max_height}"]
            notes.append(f"scaling down to {max_height}p")
        notes.append(f"re-encoding video to {target.video_codec}")

    if not want_audio:
        args += ["-an"]
        if info.has_audio:
            notes.append("dropping the audio track")
    elif can_copy_audio:
        args += ["-c:a", "copy"]
        notes.append(f"copying the {info.audio_codec} audio stream")
    else:
        args += ["-c:a", target.audio_codec, "-b:a", _audio_bitrate_for(quality, info)]
        notes.append(f"re-encoding audio to {target.audio_codec}")

    if target.extension in ("mp4", "mov", "m4a"):
        # Move the index to the front so the file streams before it is
        # fully downloaded.
        args += ["-movflags", "+faststart"]

    args.append(str(dst))

    remux = can_copy_video and (can_copy_audio or not want_audio)
    summary = "Remuxing: " if remux else "Converting: "
    summary += ", ".join(notes) + "."
    return Plan(args, summary, remux, info.duration)
