"""Conversion queue: one in-memory job registry plus a bounded worker pool."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import config, fetch
from .convert import (
    FORMATS, Format, MediaInfo, Plan, ProbeError, build_plan, probe,
    scrub_paths,
)

log = logging.getLogger("mediaconvert.jobs")

Status = Literal["queued", "fetching", "running", "done", "error", "cancelled"]

# yt-dlp can produce these containers itself, so a link job targeting one
# needs no second pass through ffmpeg.
_YTDLP_NATIVE_AUDIO = {"mp3", "m4a", "flac", "opus", "wav"}

# Tail of ffmpeg's stderr kept for diagnosing a failure.
_ERROR_TAIL_LINES = 12


@dataclass
class Job:
    id: str
    source: Path
    output: Path
    source_name: str
    download_name: str
    target_key: str
    status: Status = "queued"
    phase: str = "queued"
    progress: float = 0.0          # 0.0 - 1.0 within the current phase
    source_kind: str = "upload"    # "upload" or "link"
    source_url: str = ""
    link_title: str = ""
    summary: str = ""
    error: str = ""
    remux_only: bool = False
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    source_bytes: int = 0
    output_bytes: int = 0
    duration: float = 0.0
    speed: str = ""
    info: MediaInfo | None = None
    _proc: asyncio.subprocess.Process | None = field(default=None, repr=False)
    _task: asyncio.Task | None = field(default=None, repr=False)

    def public(self) -> dict:
        """The shape the browser polls for."""
        elapsed = (self.finished or time.time()) - (self.started or self.created)
        eta = None
        if self.status in ("running", "fetching") and 0.02 < self.progress < 1.0 and elapsed > 1:
            eta = max(0, round(elapsed / self.progress - elapsed))
        return {
            "id": self.id,
            "status": self.status,
            "phase": self.phase,
            "source_kind": self.source_kind,
            "link_title": self.link_title,
            "progress": round(self.progress, 4),
            "summary": self.summary,
            "error": self.error,
            "remux_only": self.remux_only,
            "source_name": self.source_name,
            "download_name": self.download_name,
            "target": self.target_key,
            "source_bytes": self.source_bytes,
            "output_bytes": self.output_bytes,
            "duration": round(self.duration, 2),
            "elapsed": round(elapsed, 1),
            "eta": eta,
            "speed": self.speed,
            "expires_in": max(
                0,
                round(config.RETENTION_SECONDS - (time.time() - self.finished)),
            ) if self.status == "done" else None,
        }


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._sem = asyncio.Semaphore(config.MAX_CONCURRENT_JOBS)

    # -- registry ------------------------------------------------------
    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def all(self) -> list[Job]:
        return sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)

    def queue_depth(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    # -- lifecycle -----------------------------------------------------
    def submit(
        self,
        *,
        source: Path,
        source_name: str,
        target: Format,
        quality: str,
        keep_codecs: bool,
        max_height: int | None,
        strip_audio: bool,
    ) -> Job:
        job_id = uuid.uuid4().hex
        stem = Path(source_name).stem or "converted"
        job = Job(
            id=job_id,
            source=source,
            output=config.OUTPUT_DIR / f"{job_id}.{target.extension}",
            source_name=source_name,
            download_name=f"{stem}.{target.extension}",
            target_key=target.key,
            source_bytes=source.stat().st_size if source.exists() else 0,
        )
        self._jobs[job_id] = job
        job._task = asyncio.create_task(
            self._run(job, target, quality, keep_codecs, max_height, strip_audio)
        )
        return job

    async def cancel(self, job: Job) -> None:
        if job.status in ("done", "error", "cancelled"):
            return
        job.status = "cancelled"
        if job._proc and job._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                job._proc.terminate()
        if job._task:
            job._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await job._task

    def forget(self, job: Job) -> None:
        """Drop a job and its files from disk."""
        for p in (job.source, job.output):
            with contextlib.suppress(FileNotFoundError, OSError):
                p.unlink()
        self._jobs.pop(job.id, None)

    def submit_link(
        self,
        *,
        url: str,
        info: fetch.LinkInfo,
        target: Format,
        quality: str,
        max_height: int | None,
    ) -> Job:
        """Queue a job that fetches `url` with yt-dlp before converting."""
        job_id = uuid.uuid4().hex
        stem = fetch.safe_filename(info.title)
        job = Job(
            id=job_id,
            source=config.UPLOAD_DIR / f"{job_id}.src",   # replaced after fetch
            output=config.OUTPUT_DIR / f"{job_id}.{target.extension}",
            source_name=f"{stem} ({info.extractor})",
            download_name=f"{stem}.{target.extension}",
            target_key=target.key,
            source_kind="link",
            source_url=url,
            link_title=info.title,
            duration=info.duration,
            phase="queued",
        )
        self._jobs[job_id] = job
        job._task = asyncio.create_task(
            self._run_link(job, target, quality, max_height)
        )
        return job

    # -- worker --------------------------------------------------------
    async def _run(
        self,
        job: Job,
        target: Format,
        quality: str,
        keep_codecs: bool,
        max_height: int | None,
        strip_audio: bool,
    ) -> None:
        try:
            async with self._sem:
                if job.status == "cancelled":
                    return
                job.status = "running"
                job.phase = "converting"
                job.started = time.time()

                try:
                    info = await probe(job.source)
                except ProbeError as exc:
                    job.status = "error"
                    job.error = (
                        f"That file could not be read as media ({exc}). "
                        "It may be corrupt or not a media file at all."
                    )
                    return

                job.info = info
                job.duration = info.duration

                try:
                    plan = build_plan(
                        job.source, job.output, target, info,
                        quality=quality,
                        keep_codecs=keep_codecs,
                        max_height=max_height,
                        strip_audio=strip_audio,
                    )
                except ValueError as exc:
                    job.status = "error"
                    job.error = str(exc)
                    return

                job.summary = plan.summary
                job.remux_only = plan.remux_only
                log.info("job %s: %s", job.id, plan.command_preview)

                ok = await self._execute(job, plan)
                if not ok:
                    return

                if not job.output.exists() or job.output.stat().st_size == 0:
                    job.status = "error"
                    job.error = "ffmpeg finished but produced an empty file."
                    return

                job.output_bytes = job.output.stat().st_size
                job.progress = 1.0
                job.status = "done"
                job.phase = "done"
                job.finished = time.time()
                log.info(
                    "job %s done in %.1fs (%s -> %s bytes)",
                    job.id, job.finished - job.started,
                    job.source_bytes, job.output_bytes,
                )
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.finished = time.time()
            raise
        except Exception:
            log.exception("job %s crashed", job.id)
            job.status = "error"
            job.error = "The server hit an unexpected error running this conversion."
            job.finished = time.time()
        finally:
            # The upload is no longer needed once the output exists.
            if job.status in ("done", "error", "cancelled"):
                with contextlib.suppress(FileNotFoundError, OSError):
                    job.source.unlink()
                if job.status != "done":
                    with contextlib.suppress(FileNotFoundError, OSError):
                        job.output.unlink()
                if not job.finished:
                    job.finished = time.time()

    async def _execute(self, job: Job, plan: Plan) -> bool:
        """Run ffmpeg, streaming -progress output to update job.progress."""
        args = plan.args + ["-progress", "pipe:1", "-nostats"]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
        job._proc = proc

        stderr_tail: list[str] = []

        async def pump_progress() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                key, _, value = line.partition("=")
                if key == "out_time_us" and job.duration > 0:
                    try:
                        seconds = int(value) / 1_000_000
                    except ValueError:
                        continue
                    job.progress = min(0.999, max(0.0, seconds / job.duration))
                elif key == "speed":
                    job.speed = value.strip()
                elif key == "progress" and value == "end":
                    break

        async def pump_stderr() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                text = raw.decode("utf-8", "replace").rstrip()
                if text:
                    stderr_tail.append(text)
                    del stderr_tail[:-_ERROR_TAIL_LINES]

        try:
            await asyncio.wait_for(
                asyncio.gather(pump_progress(), pump_stderr(), proc.wait()),
                timeout=config.JOB_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            job.status = "error"
            job.error = (
                f"Conversion exceeded the {config.JOB_TIMEOUT_SECONDS // 60} minute "
                "limit and was stopped."
            )
            return False

        if job.status == "cancelled":
            return False

        if proc.returncode != 0:
            job.status = "error"
            detail = next(
                (
                    ln for ln in reversed(stderr_tail)
                    if ln and not ln.startswith(("  ", "frame=", "size="))
                ),
                "",
            )
            job.error = (
                f"ffmpeg exited with code {proc.returncode}."
                + (f" {scrub_paths(detail)}" if detail else "")
            )
            log.warning("job %s failed: %s", job.id, " | ".join(stderr_tail[-4:]))
            return False

        return True


    async def _run_link(
        self,
        job: Job,
        target: Format,
        quality: str,
        max_height: int | None,
    ) -> None:
        """Fetch with yt-dlp, then convert only if the result is not already
        in the requested format."""
        downloaded: Path | None = None
        try:
            async with self._sem:
                if job.status == "cancelled":
                    return

                job.status = "fetching"
                job.phase = "downloading"
                job.started = time.time()

                audio_only = target.kind == "audio"
                # Ask yt-dlp for the final format directly when it can make it.
                native = (
                    target.extension
                    if audio_only and target.extension in _YTDLP_NATIVE_AUDIO
                    else ("mp4" if not audio_only else "mp3")
                )

                def on_progress(fraction: float, speed: float) -> None:
                    job.progress = fraction
                    if speed > 0:
                        job.speed = f"{speed / 1_048_576:.1f} MB/s"

                job.summary = (
                    f"Downloading audio from {job.link_title or 'the link'}."
                    if audio_only else
                    f"Downloading video from {job.link_title or 'the link'}."
                )

                try:
                    downloaded = await fetch.download(
                        job.source_url,
                        config.UPLOAD_DIR,
                        job.id,
                        audio_only=audio_only,
                        audio_format=native if audio_only else "mp3",
                        on_progress=on_progress,
                        timeout=config.JOB_TIMEOUT_SECONDS,
                    )
                except fetch.FetchError as exc:
                    job.status = "error"
                    job.error = str(exc)
                    return

                if job.status == "cancelled":
                    return

                job.source = downloaded
                job.source_bytes = downloaded.stat().st_size
                job.progress = 1.0

                # yt-dlp already produced the requested container: publish it.
                if downloaded.suffix.lstrip(".").lower() == target.extension:
                    job.phase = "converting"
                    job.status = "running"
                    downloaded.replace(job.output)
                    job.source = job.output
                    job.output_bytes = job.output.stat().st_size
                    job.summary = (
                        f"Downloaded straight to {target.label}; no re-encode needed."
                    )
                    job.remux_only = True
                    job.progress = 1.0
                    job.status = "done"
                    job.phase = "done"
                    job.finished = time.time()
                    log.info("link job %s done via direct download", job.id)
                    return

                # Otherwise run it through the normal conversion path.
                job.status = "running"
                job.phase = "converting"
                job.progress = 0.0

                try:
                    info = await probe(job.source)
                except ProbeError as exc:
                    job.status = "error"
                    job.error = f"The downloaded file could not be read ({exc})."
                    return

                job.info = info
                job.duration = info.duration or job.duration

                try:
                    plan = build_plan(
                        job.source, job.output, target, info,
                        quality=quality,
                        keep_codecs=True,
                        max_height=max_height,
                        strip_audio=False,
                    )
                except ValueError as exc:
                    job.status = "error"
                    job.error = str(exc)
                    return

                job.summary = plan.summary
                job.remux_only = plan.remux_only

                if not await self._execute(job, plan):
                    return
                if not job.output.exists() or job.output.stat().st_size == 0:
                    job.status = "error"
                    job.error = "ffmpeg finished but produced an empty file."
                    return

                job.output_bytes = job.output.stat().st_size
                job.progress = 1.0
                job.status = "done"
                job.phase = "done"
                job.finished = time.time()
                log.info("link job %s done in %.1fs", job.id, job.finished - job.started)

        except asyncio.CancelledError:
            job.status = "cancelled"
            job.finished = time.time()
            raise
        except Exception:
            log.exception("link job %s crashed", job.id)
            job.status = "error"
            job.error = "The server hit an unexpected error fetching that link."
            job.finished = time.time()
        finally:
            if job.status in ("done", "error", "cancelled"):
                # Remove the intermediate download unless it became the output.
                if job.source != job.output:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        job.source.unlink()
                for leftover in config.UPLOAD_DIR.glob(f"{job.id}.*"):
                    if leftover != job.output:
                        with contextlib.suppress(FileNotFoundError, OSError):
                            leftover.unlink()
                if job.status != "done":
                    with contextlib.suppress(FileNotFoundError, OSError):
                        job.output.unlink()
                if not job.finished:
                    job.finished = time.time()


# --------------------------------------------------------------------------
# Housekeeping
# --------------------------------------------------------------------------

async def sweep(store: JobStore) -> int:
    """Delete expired outputs and orphaned uploads. Returns files removed."""
    now = time.time()
    removed = 0

    for job in store.all():
        if job.status == "done" and now - job.finished > config.RETENTION_SECONDS:
            store.forget(job)
            removed += 1
        elif job.status in ("error", "cancelled") and now - job.finished > 900:
            store.forget(job)

    known = {p for j in store.all() for p in (j.source, j.output)}
    for directory, age in (
        (config.UPLOAD_DIR, config.UPLOAD_RETENTION_SECONDS),
        (config.OUTPUT_DIR, config.RETENTION_SECONDS),
    ):
        if not directory.exists():
            continue
        for path in directory.iterdir():
            if not path.is_file() or path in known:
                continue
            try:
                if now - path.stat().st_mtime > age:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


async def sweep_forever(store: JobStore) -> None:
    while True:
        try:
            n = await sweep(store)
            if n:
                log.info("cleanup removed %d file(s)", n)
        except Exception:
            log.exception("cleanup pass failed")
        await asyncio.sleep(600)
