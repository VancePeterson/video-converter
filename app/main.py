"""HTTP API and static site for the converter.

Uploads arrive as fixed-size chunks so that no single request exceeds the
Cloudflare proxy's request-body limit (100 MB on Free and Pro plans).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import os
import time
import uuid
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, fetch
from .convert import ACCEPTED_INPUT_EXTENSIONS, FORMATS, QUALITIES
from .jobs import JobStore, sweep_forever

logging.basicConfig(
    level=os.environ.get("MC_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("mediaconvert")

STATIC_DIR = Path(__file__).parent / "static"
COOKIE_NAME = "mc_session"
SESSION_TTL = 30 * 24 * 3600

# The cookie is Secure by default, which is correct behind the tunnel.
# Set MC_COOKIE_INSECURE=1 only to test over plain HTTP on the LAN.
COOKIE_SECURE = os.environ.get("MC_COOKIE_INSECURE", "") not in ("1", "true", "yes")

store = JobStore()


# --------------------------------------------------------------------------
# Upload bookkeeping
# --------------------------------------------------------------------------

@dataclass
class Upload:
    id: str
    filename: str
    size: int
    path: Path
    chunk_count: int
    received: set[int] = field(default_factory=set)
    created: float = field(default_factory=time.time)
    completed: bool = False

    @property
    def is_complete(self) -> bool:
        return len(self.received) == self.chunk_count


uploads: dict[str, Upload] = {}


def human_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(n)
    i = 0
    while size >= 1024 and i < len(units) - 1:
        size /= 1024
        i += 1
    return f"{size:.1f} {units[i]}" if i and size < 10 else f"{size:.0f} {units[i]}"


def clean_filename(raw: str) -> str:
    """Keep only the base name, with separators and control characters out.

    The stored path is generated server-side, so this is about what gets
    echoed back and used to name the download, not about disk safety.
    """
    base = PurePosixPath(raw.replace("\\", "/")).name
    base = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", base).strip(" .")
    return base[:200] or "upload"


# --------------------------------------------------------------------------
# Optional shared-password gate
# --------------------------------------------------------------------------

def _session_key() -> bytes:
    return hashlib.sha256(
        b"mediaconvert.v1|" + config.ACCESS_PASSWORD.encode("utf-8")
    ).digest()


def _mint_token() -> str:
    expiry = str(int(time.time() + SESSION_TTL))
    sig = hmac.new(_session_key(), expiry.encode(), hashlib.sha256).hexdigest()
    return f"{expiry}.{sig}"


def _token_valid(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expiry, _, sig = token.partition(".")
    expected = hmac.new(_session_key(), expiry.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        return int(expiry) > time.time()
    except ValueError:
        return False


def require_auth(request: Request) -> None:
    """Dependency enforcing the shared password, when one is configured."""
    if not config.ACCESS_PASSWORD:
        return
    if _token_valid(request.cookies.get(COOKIE_NAME)):
        return
    header = request.headers.get("x-mc-password", "")
    if header and hmac.compare_digest(header, config.ACCESS_PASSWORD):
        return
    raise HTTPException(status_code=401, detail="Password required.")


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------

app = FastAPI(title="Video Converter", docs_url=None, redoc_url=None)


@app.on_event("startup")
async def _startup() -> None:
    config.ensure_dirs()
    app.state.sweeper = asyncio.create_task(sweep_forever(store))
    log.info(
        "ready: bind=%s data=%s chunk=%dMiB max=%dGiB concurrency=%d "
        "yt-dlp=%s auth=%s",
        config.BIND_HOST,
        config.DATA_DIR,
        config.CHUNK_BYTES // 1024 // 1024,
        config.MAX_FILE_BYTES // 1024**3,
        config.MAX_CONCURRENT_JOBS,
        "yes" if fetch.available() else "no",
        "password" if config.ACCESS_PASSWORD else "open",
    )
    if config.BIND_HOST not in ("127.0.0.1", "localhost", "::1") and not config.ACCESS_PASSWORD:
        log.warning(
            "listening on %s with no password: anyone who can reach this port "
            "can run conversions on this host. Set MC_PASSWORD, put Cloudflare "
            "Access in front of it, or firewall the port to the tunnel host.",
            config.BIND_HOST,
        )


@app.on_event("shutdown")
async def _shutdown() -> None:
    task = getattr(app.state, "sweeper", None)
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@app.get("/healthz")
async def healthz() -> dict:
    return {
        "ok": True,
        "jobs_active": store.queue_depth(),
        "yt_dlp": fetch.available(),
    }


@app.post("/api/login")
async def login(response: Response, payload: dict = Body(...)) -> dict:
    if not config.ACCESS_PASSWORD:
        return {"ok": True, "required": False}
    supplied = str(payload.get("password", ""))
    if not hmac.compare_digest(supplied, config.ACCESS_PASSWORD):
        await asyncio.sleep(1.0)   # blunt the guessing rate
        raise HTTPException(status_code=401, detail="Wrong password.")
    response.set_cookie(
        COOKIE_NAME, _mint_token(),
        max_age=SESSION_TTL, httponly=True, samesite="lax", secure=COOKIE_SECURE, path="/",
    )
    return {"ok": True, "required": True}


@app.get("/api/config")
async def api_config(request: Request) -> dict:
    authed = not config.ACCESS_PASSWORD or _token_valid(request.cookies.get(COOKIE_NAME))
    return {
        "formats": [
            {
                "key": f.key, "label": f.label, "kind": f.kind,
                "extension": f.extension, "note": f.note,
            }
            for f in FORMATS.values()
        ],
        "qualities": list(QUALITIES),
        "chunk_bytes": config.CHUNK_BYTES,
        "max_file_bytes": config.MAX_FILE_BYTES,
        "accepted_extensions": sorted(ACCEPTED_INPUT_EXTENSIONS),
        "retention_seconds": config.RETENTION_SECONDS,
        "yt_dlp": fetch.available(),
        "auth_required": bool(config.ACCESS_PASSWORD),
        "authenticated": authed,
    }


# --------------------------------------------------------------------------
# Chunked upload
# --------------------------------------------------------------------------

class StartUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=512)
    size: int = Field(gt=0)


@app.post("/api/uploads", dependencies=[Depends(require_auth)])
async def start_upload(payload: StartUpload) -> dict:
    if payload.size > config.MAX_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"That file is {human_bytes(payload.size)}. The limit is "
                f"{human_bytes(config.MAX_FILE_BYTES)}."
            ),
        )

    filename = clean_filename(payload.filename)
    suffix = Path(filename).suffix.lower()
    if suffix and suffix not in ACCEPTED_INPUT_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"{suffix} files are not accepted.",
        )

    upload_id = uuid.uuid4().hex
    path = config.UPLOAD_DIR / f"{upload_id}{suffix or '.bin'}"
    chunk_count = max(1, -(-payload.size // config.CHUNK_BYTES))

    # Preallocate so chunks can be written at their offsets in any order.
    with open(path, "wb") as fh:
        fh.truncate(payload.size)

    uploads[upload_id] = Upload(
        id=upload_id,
        filename=filename,
        size=payload.size,
        path=path,
        chunk_count=chunk_count,
    )
    return {
        "upload_id": upload_id,
        "chunk_bytes": config.CHUNK_BYTES,
        "chunk_count": chunk_count,
    }


@app.put("/api/uploads/{upload_id}/chunk/{index}", dependencies=[Depends(require_auth)])
async def put_chunk(upload_id: str, index: int, request: Request) -> dict:
    up = uploads.get(upload_id)
    if up is None:
        raise HTTPException(status_code=404, detail="Unknown upload. Start over.")
    if up.completed:
        raise HTTPException(status_code=409, detail="That upload is already finished.")
    if not 0 <= index < up.chunk_count:
        raise HTTPException(status_code=400, detail="Chunk index out of range.")

    offset = index * config.CHUNK_BYTES
    expected = min(config.CHUNK_BYTES, up.size - offset)

    body = await request.body()
    if len(body) != expected:
        raise HTTPException(
            status_code=400,
            detail=f"Chunk {index} was {len(body)} bytes, expected {expected}.",
        )

    def _write() -> None:
        fd = os.open(up.path, os.O_WRONLY)
        try:
            os.pwrite(fd, body, offset)
        finally:
            os.close(fd)

    await asyncio.to_thread(_write)
    up.received.add(index)
    return {"received": len(up.received), "of": up.chunk_count}


class CompleteUpload(BaseModel):
    target: str
    quality: str = "balanced"
    keep_codecs: bool = True
    max_height: int | None = None
    strip_audio: bool = False


@app.post("/api/uploads/{upload_id}/complete", dependencies=[Depends(require_auth)])
async def complete_upload(upload_id: str, payload: CompleteUpload) -> dict:
    up = uploads.get(upload_id)
    if up is None:
        raise HTTPException(status_code=404, detail="Unknown upload. Start over.")
    if not up.is_complete:
        missing = sorted(set(range(up.chunk_count)) - up.received)[:10]
        raise HTTPException(
            status_code=400,
            detail=f"Upload incomplete; missing chunk(s) {missing}.",
        )

    target = FORMATS.get(payload.target)
    if target is None:
        raise HTTPException(status_code=400, detail="Unknown output format.")

    up.completed = True
    uploads.pop(upload_id, None)

    job = store.submit(
        source=up.path,
        source_name=up.filename,
        target=target,
        quality=payload.quality,
        keep_codecs=payload.keep_codecs,
        max_height=payload.max_height,
        strip_audio=payload.strip_audio,
    )
    return job.public()


# --------------------------------------------------------------------------
# Links
# --------------------------------------------------------------------------

class LinkRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


@app.post("/api/links/inspect", dependencies=[Depends(require_auth)])
async def inspect_link(payload: LinkRequest) -> dict:
    try:
        url = fetch.validate_url(payload.url)
        info = await fetch.read_info(url)
    except fetch.FetchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {
        "title": info.title,
        "duration": info.duration,
        "uploader": info.uploader,
        "source": info.extractor,
        "thumbnail": info.thumbnail,
    }


class LinkJob(LinkRequest):
    target: str = "mp3"
    quality: str = "balanced"
    max_height: int | None = None


@app.post("/api/links", dependencies=[Depends(require_auth)])
async def create_link_job(payload: LinkJob) -> dict:
    if not fetch.available():
        raise HTTPException(
            status_code=503,
            detail="yt-dlp is not installed on this server.",
        )
    target = FORMATS.get(payload.target)
    if target is None:
        raise HTTPException(status_code=400, detail="Unknown output format.")
    try:
        url = fetch.validate_url(payload.url)
        info = await fetch.read_info(url)
    except fetch.FetchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    job = store.submit_link(
        url=url,
        info=info,
        target=target,
        quality=payload.quality,
        max_height=payload.max_height,
    )
    return job.public()


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------

@app.get("/api/jobs", dependencies=[Depends(require_auth)])
async def list_jobs() -> dict:
    return {"jobs": [j.public() for j in store.all()]}


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_auth)])
async def get_job(job_id: str) -> dict:
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job.")
    return job.public()


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_auth)])
async def delete_job(job_id: str) -> dict:
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job.")
    await store.cancel(job)
    store.forget(job)
    return {"ok": True}


@app.get("/download/{job_id}", dependencies=[Depends(require_auth)])
async def download_output(job_id: str):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="That file has expired.")
    if job.status != "done":
        raise HTTPException(status_code=409, detail="That conversion is not finished.")
    if not job.output.exists():
        raise HTTPException(status_code=410, detail="That file is no longer on disk.")

    name = job.download_name
    ascii_name = name.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return FileResponse(
        job.output,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(name)}"
            ),
            # A converted file belongs to one job and one person.
            "Cache-Control": "no-store, private",
        },
    )


# --------------------------------------------------------------------------
# Static site
# --------------------------------------------------------------------------

class NoCacheStatic(StaticFiles):
    """Static files that must always be revalidated.

    The page is edited in place on the server and there is no build step
    that fingerprints filenames, so a cached copy of style.css or app.js
    outlives a deploy. `no-cache` still allows storing the file; it just
    forces a conditional request, which the ETag answers with a 304. It
    also stops a CDN in front of the tunnel serving a stale asset after
    an update.
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache"},
    )


@app.exception_handler(413)
async def too_large(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=413, content={"detail": str(exc.detail)})


app.mount("/static", NoCacheStatic(directory=STATIC_DIR), name="static")
