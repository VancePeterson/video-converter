"""Runtime configuration, all overridable by environment variables."""
from __future__ import annotations

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser()


# Where uploads, in-progress work and finished files live.
DATA_DIR = _path("MC_DATA_DIR", "/var/lib/mediaconvert")
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"

# Largest single source file accepted, in bytes. Default 8 GiB.
MAX_FILE_BYTES = _int("MC_MAX_FILE_BYTES", 8 * 1024**3)

# Size of each upload chunk the browser sends. Must stay under the
# Cloudflare proxy body limit (100 MB on Free/Pro, 200 MB Business).
# 48 MiB leaves comfortable headroom.
CHUNK_BYTES = _int("MC_CHUNK_BYTES", 48 * 1024 * 1024)

# How long a finished file is kept before the cleanup timer removes it.
RETENTION_SECONDS = _int("MC_RETENTION_SECONDS", 6 * 3600)

# Abandoned uploads (no completion call) are swept sooner.
UPLOAD_RETENTION_SECONDS = _int("MC_UPLOAD_RETENTION_SECONDS", 2 * 3600)

# How many ffmpeg processes may run at once.
MAX_CONCURRENT_JOBS = _int("MC_MAX_CONCURRENT_JOBS", 2)

# Hard ceiling on a single conversion, in seconds. Default 4 hours.
JOB_TIMEOUT_SECONDS = _int("MC_JOB_TIMEOUT_SECONDS", 4 * 3600)

# Longest clip accepted for GIF output, in seconds. palettegen buffers
# frames, so its memory grows linearly with duration (~26 MiB per second
# of 1080p source at 480p/15fps). Without a cap, one long GIF request can
# exhaust the container's RAM.
MAX_GIF_SECONDS = _int("MC_MAX_GIF_SECONDS", 60)

# Threads handed to each ffmpeg process. 0 lets ffmpeg decide.
FFMPEG_THREADS = _int("MC_FFMPEG_THREADS", 0)

# The address uvicorn was told to bind to. Set in the environment file and
# used here only to warn when the service is exposed without a password;
# uvicorn itself is what actually binds.
BIND_HOST = os.environ.get("MC_BIND_HOST", "127.0.0.1")

# Optional shared password. Empty string disables the gate entirely.
# Prefer putting Cloudflare Access in front instead; see README.
ACCESS_PASSWORD = os.environ.get("MC_PASSWORD", "")

FFMPEG = os.environ.get("MC_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("MC_FFPROBE", "ffprobe")


def ensure_dirs() -> None:
    for d in (DATA_DIR, UPLOAD_DIR, OUTPUT_DIR):
        d.mkdir(parents=True, exist_ok=True)
