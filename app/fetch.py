"""Fetch media from a link with yt-dlp, then hand it to the normal pipeline.

Two steps: read metadata first (cheap, and lets us reject over-long media
before spending bandwidth), then download. yt-dlp is always invoked as a
subprocess with an argument list, never through a shell.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("mediaconvert.fetch")

# Longest media we will pull from a link, in seconds. Default 3 hours.
MAX_LINK_DURATION = int(os.environ.get("MC_MAX_LINK_DURATION", 3 * 3600))

# Optional comma-separated host allowlist, e.g. "youtube.com,vimeo.com".
# Empty means "any public host".
_raw_allow = os.environ.get("MC_LINK_ALLOWED_HOSTS", "").strip()
ALLOWED_HOSTS: tuple[str, ...] = tuple(
    h.strip().lower().lstrip(".") for h in _raw_allow.split(",") if h.strip()
)

_UNSAFE_NAME = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


class FetchError(RuntimeError):
    """A link could not be resolved or downloaded."""


@dataclass
class LinkInfo:
    title: str
    duration: float
    uploader: str
    extractor: str
    thumbnail: str = ""
    is_live: bool = False


def safe_filename(name: str, fallback: str = "download") -> str:
    """Reduce a title to something safe to write to disk and to serve."""
    cleaned = _UNSAFE_NAME.sub(" ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned[:120].strip(" .")
    return cleaned or fallback


def yt_dlp_command() -> list[str] | None:
    """Locate yt-dlp: the venv module first, then a binary on PATH."""
    binary = shutil.which("yt-dlp")
    if binary:
        return [binary]
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return None
    return [sys.executable, "-m", "yt_dlp"]


def available() -> bool:
    return yt_dlp_command() is not None


def validate_url(raw: str) -> str:
    """Reject anything that is not a public http(s) URL.

    The service may sit behind a public tunnel, so a user-supplied URL must
    not be usable to reach the LXC's own network. Hostnames are resolved and
    every resulting address is checked before the link is accepted.
    """
    raw = (raw or "").strip()
    if not raw:
        raise FetchError("Paste a link first.")
    if len(raw) > 2048:
        raise FetchError("That link is too long.")

    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise FetchError("Only http and https links are supported.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise FetchError("That link has no hostname.")

    if ALLOWED_HOSTS and not any(
        host == a or host.endswith("." + a) for a in ALLOWED_HOSTS
    ):
        raise FetchError(
            "Links from that site are not allowed on this server. "
            f"Allowed: {', '.join(ALLOWED_HOSTS)}."
        )

    try:
        resolved = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise FetchError(f"Could not resolve {host}.") from None

    for family, _, _, _, sockaddr in resolved:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        ):
            raise FetchError("That link points at a private address.")

    return raw


async def _run(args: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise FetchError("The site took too long to respond.") from None
    return proc.returncode or 0, out, err


# Failures that almost always mean the extractor is out of date. YouTube
# changes its player regularly and breaks older yt-dlp releases.
_STALE_SIGNS = (
    "player response",
    "unable to extract",
    "sign in to confirm",
    "nsig extraction failed",
    "requested format is not available",
)


# A link fetch is re-run from scratch this many times before giving up.
# YouTube refuses a signed media URL often enough that one attempt is not
# dependable: a measured 1 run in 4 failed this way, and the attempt
# straight after it succeeded.
# Measured against YouTube: a single attempt succeeded roughly 3 times in
# 5, and three attempts 5 times in 6. Forcing a different player client
# was no better (default 3/5, tv_embedded 2/5, android_vr 0/5), so the
# only lever that works is trying again, with the gap widening each time
# in case the refusal is rate limiting rather than a stale URL.
FETCH_ATTEMPTS = 5
_RETRY_BACKOFF = (2.0, 5.0, 10.0, 20.0)

# Failures worth another go. These concern the transfer or a refused URL,
# not a missing video or a broken extractor, so fresh extraction has a
# real chance of working.
_TRANSIENT_SIGNS = (
    "403", "429", "unable to download video data", "read timed out",
    "connection reset", "connection aborted", "temporary failure",
    "timed out",
)


def _is_transient(message: str) -> bool:
    low = message.lower()
    if "unavailable" in low or "private" in low or "drm" in low:
        return False
    return any(sign in low for sign in _TRANSIENT_SIGNS)


def _clean_error(stderr: bytes) -> str:
    """Turn yt-dlp's stderr into one sentence worth showing a user."""
    text = stderr.decode("utf-8", "replace")
    lines = [
        ln.strip() for ln in text.splitlines()
        if ln.strip() and "Deprecated" not in ln
    ]

    raw = ""
    for line in reversed(lines):
        if line.startswith("ERROR:"):
            raw = line[6:].strip()
            break
    if not raw:
        raw = lines[-1] if lines else "yt-dlp failed."

    low = raw.lower()

    # Well-known failures get a message that says what to actually do.
    if "sign in to confirm" in low or "not a bot" in low:
        return (
            "The site asked this server to prove it is not a bot. That usually "
            "clears up on its own; updating yt-dlp often helps too."
        )
    if "private video" in low:
        return "That video is private."
    if "unavailable" in low or "removed by the uploader" in low:
        return "That video is unavailable or has been removed."
    if "age" in low and "restrict" in low:
        return "That video is age restricted and cannot be fetched without sign-in."
    if "unsupported url" in low:
        return "That site is not supported."
    if "is not a valid url" in low or "unable to download webpage" in low:
        return f"Could not reach that link. {raw[:160]}"

    # Otherwise strip the bug-tracker boilerplate, keeping the useful part.
    msg = re.sub(r"^\[[^\]]+\]\s*", "", raw)
    msg = re.sub(
        r"[;.,]?\s*(please report|report this issue)\b.*$",
        "", msg, flags=re.IGNORECASE,
    )
    msg = re.sub(r"https?://\S+", "", msg).strip(" ,;.")
    # If the cleanup gutted the message, keep the original instead.
    if len(msg) < 15:
        msg = raw.strip(" ,;.")

    low = msg.lower()
    if "403" in low and "forbidden" in low:
        # Verified against the current yt-dlp: the same URL that fails
        # this way succeeds on a later attempt, so this is YouTube
        # refusing a media URL rather than a broken extractor.
        msg += (
            ". YouTube refused the download this time, which it does "
            "intermittently. Trying again usually works"
        )
    elif any(sign in low for sign in _STALE_SIGNS):
        msg += (
            ". This usually means yt-dlp on this server is out of date; "
            "run the yt-dlp update unit and try again"
        )
    return msg[:300] or "yt-dlp failed."


async def read_info(url: str) -> LinkInfo:
    """Resolve a link's metadata without downloading the media."""
    cmd = yt_dlp_command()
    if cmd is None:
        raise FetchError(
            "yt-dlp is not installed on this server, so links cannot be fetched."
        )

    args = cmd + [
        "--no-warnings", "--no-playlist", "--skip-download",
        "--no-call-home", "--socket-timeout", "20", "--retries", "2",
        "--dump-single-json", url,
    ]
    code, out, err = await _run(args, timeout=90)
    if code != 0:
        raise FetchError(_clean_error(err))

    try:
        data = json.loads(out or b"{}")
    except json.JSONDecodeError:
        raise FetchError("Could not read that link's details.") from None

    if data.get("_type") == "playlist":
        entries = data.get("entries") or []
        if not entries:
            raise FetchError("That link is an empty playlist.")
        data = entries[0]

    duration = float(data.get("duration") or 0.0)
    if data.get("is_live"):
        raise FetchError("Live streams cannot be converted.")
    if duration and duration > MAX_LINK_DURATION:
        raise FetchError(
            f"That media is {duration / 60:.0f} minutes long; the limit is "
            f"{MAX_LINK_DURATION // 60} minutes."
        )

    return LinkInfo(
        title=data.get("title") or "download",
        duration=duration,
        uploader=data.get("uploader") or data.get("channel") or "",
        extractor=data.get("extractor_key") or data.get("extractor") or "link",
        thumbnail=data.get("thumbnail") or "",
        is_live=bool(data.get("is_live")),
    )


async def download(
    url: str,
    dest_dir: Path,
    stem: str,
    *,
    audio_only: bool,
    audio_format: str = "mp3",
    audio_quality: str = "0",
    on_progress=None,
    timeout: float = 3600,
) -> Path:
    """Download `url` into `dest_dir`, returning the resulting file.

    With `audio_only`, yt-dlp extracts and transcodes to `audio_format`
    directly. Otherwise the best video+audio pair is merged into an MP4.
    """
    cmd = yt_dlp_command()
    if cmd is None:
        raise FetchError("yt-dlp is not installed on this server.")

    template = str(dest_dir / f"{stem}.%(ext)s")
    args = cmd + [
        "--no-warnings", "--no-playlist", "--no-call-home",
        "--socket-timeout", "20", "--no-part",
        # YouTube hands out signed, time-limited media URLs and rejects
        # them with a 403 often enough that a single attempt is not
        # reliable. --retries covers the transfer itself;
        # --extractor-retries re-runs extraction, which is what actually
        # helps, because the retry gets freshly signed URLs rather than
        # hammering a URL YouTube has already refused.
        "--retries", "5",
        "--fragment-retries", "10",
        "--extractor-retries", "3",
        "--retry-sleep", "http:exp=1:8",
        "--newline",
        "--progress-template",
        "MCPROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
        "%(progress.total_bytes_estimate)s|%(progress.speed)s",
        "-o", template,
    ]

    if audio_only:
        args += [
            "-f", "bestaudio/best",
            "--extract-audio",
            "--audio-format", audio_format,
            "--audio-quality", audio_quality,
        ]
    else:
        args += [
            "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format", "mp4",
        ]

    args.append(url)
    log.info("fetching %s (audio_only=%s)", url, audio_only)

    # One attempt. Factored out so the whole command can be re-run:
    # yt-dlp's own --retries reuse a URL YouTube has already refused,
    # whereas a fresh run re-extracts and gets newly signed ones.
    async def attempt() -> Path:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )

        stderr_tail: list[str] = []

        async def pump_out() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("MCPROG|"):
                    continue
                if on_progress is None:
                    continue
                parts = line.split("|")
                if len(parts) < 5:
                    continue
                done = _num(parts[1])
                total = _num(parts[2]) or _num(parts[3])
                if total > 0:
                    on_progress(min(0.999, done / total), _num(parts[4]))

        async def pump_err() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                text = raw.decode("utf-8", "replace").rstrip()
                if text:
                    stderr_tail.append(text)
                    del stderr_tail[:-20]

        try:
            await asyncio.wait_for(
                asyncio.gather(pump_out(), pump_err(), proc.wait()),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise FetchError("The download took too long and was stopped.") from None

        if proc.returncode != 0:
            raise FetchError(_clean_error("\n".join(stderr_tail).encode()))

        matches = sorted(dest_dir.glob(f"{stem}.*"), key=lambda p: p.stat().st_size)
        if not matches:
            raise FetchError("The download finished but produced no file.")
        return matches[-1]

    for number in range(1, FETCH_ATTEMPTS + 1):
        # A failed attempt can leave a truncated file behind, which the
        # glob inside attempt() would otherwise happily return.
        for stale in dest_dir.glob(f"{stem}.*"):
            try:
                stale.unlink()
            except OSError:
                pass
        try:
            return await attempt()
        except FetchError as exc:
            if number == FETCH_ATTEMPTS or not _is_transient(str(exc)):
                raise
            log.warning(
                "fetch attempt %d/%d failed (%s); re-extracting",
                number, FETCH_ATTEMPTS, exc,
            )
            if on_progress is not None:
                on_progress(0.0, 0.0)
            await asyncio.sleep(_RETRY_BACKOFF[number - 1])

    raise FetchError("The download could not be completed.")


def _num(value: str) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if f != f else f  # drop NaN
