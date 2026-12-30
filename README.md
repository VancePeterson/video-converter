# Video Converter

A self-hosted web front end for ffmpeg. Drop in a file, pick a format, get it
back. Built to run in an LXC container and be published through a Cloudflare
tunnel.

- **MOV → MP4 is the fast path.** An iPhone `.mov` is usually already H.264 +
  AAC, which is legal inside an MP4 container. The server detects this and
  *remuxes* instead of re-encoding: a 4 GB file finishes in seconds, with no
  quality loss and no CPU burned. Re-encoding only happens when the codecs
  genuinely need changing, or when you ask for it.
- **Also converts** between MP4, MOV, MKV, WebM, AVI and animated GIF, and
  extracts audio to MP3, M4A, WAV, FLAC or Opus.
- **Pulls audio from a link.** Paste a YouTube (or other site) URL and get an
  MP3, or grab the video as MP4. Handled by `yt-dlp`.
- **Uploads in chunks**, so files far larger than Cloudflare's request-body
  limit go through fine. See [Why chunked uploads](#why-chunked-uploads).
- **Deletes everything on a timer.** Converted files are removed after six
  hours by default; source uploads are deleted as soon as the job finishes.

---

## Install on the LXC

A Debian 12 or Ubuntu container with 2 vCPU and 2 GB RAM is plenty. Video
work is CPU-bound, so give it more cores if you plan to re-encode often.

```bash
git clone <your-remote> /srv/video-converter
cd /srv/video-converter
sudo ./deploy/install.sh
```

The script installs ffmpeg and Python, creates a `mediaconvert` service
account, builds a virtualenv in `/opt/video-converter`, installs the systemd
units, starts the service on `127.0.0.1:8099`, and enables a weekly yt-dlp
update timer. It finishes by checking `/healthz` and tells you if the service
did not come up.

> **Give the container enough disk.** A conversion holds the source and the
> output at the same time, so budget roughly 2.5× your largest expected file
> under `/var/lib/mediaconvert`. Ideally give that path its own mount, so a
> runaway upload fills it rather than the container's root filesystem.

Measured on a 30s 1080p30 clip, peak memory per ffmpeg process: a remux or
audio extract needs ~19 MiB, an x264 1080p re-encode ~750 MiB, VP9 ~450 MiB.
GIF is the outlier — `palettegen` buffers frames, so it costs roughly 26 MiB
per second of source and is capped at `MC_MAX_GIF_SECONDS` for that reason.
With the default of two concurrent jobs, 4 GB of RAM covers the worst case.

### Unprivileged LXC note

Nothing here needs privileged mode, device passthrough or nesting. If you
want hardware encoding later you would need to pass through `/dev/dri`, but
the default build is pure CPU and runs fine unprivileged.

---

## Expose it with a Cloudflare tunnel

```bash
cloudflared tunnel login
cloudflared tunnel create video-converter
cloudflared tunnel route dns video-converter convert.example.com
```

Copy `deploy/cloudflared-config.example.yml` to `/etc/cloudflared/config.yml`,
fill in the tunnel UUID and hostname, then:

```bash
cloudflared service install
sudo systemctl enable --now cloudflared
```

The app binds to loopback only, so the tunnel is the sole way in. Nothing is
published on the LAN and no port is forwarded on your router.

### Lock it down before you share the hostname

The service has no accounts. Anyone who reaches the URL can spend your CPU
and bandwidth. Pick one:

**Cloudflare Access (recommended).** In Zero Trust → Access → Applications,
add a self-hosted app for `convert.example.com` and require your email. Auth
happens at Cloudflare's edge, so unauthenticated traffic never reaches the
container.

**Shared password (fallback).** Uncomment `MC_PASSWORD` in
`/etc/systemd/system/video-converter.service`, then
`systemctl daemon-reload && systemctl restart video-converter`. This is a
single shared secret with a signed session cookie — fine for personal use,
but Access is strictly better. The cookie is marked `Secure`, which the
tunnel satisfies; for plain-HTTP LAN testing set `MC_COOKIE_INSECURE=1`.

---

## Why chunked uploads

Cloudflare's proxy caps request bodies at **100 MB** on Free and Pro plans
(200 MB on Business). That cap applies to tunnels. A single-request upload of
a 300 MB video would be rejected at the edge before it ever reached the LXC,
and the error would look like a server fault.

So the browser slices the file into 48 MiB pieces and `PUT`s them one at a
time; the server writes each piece at its byte offset into a preallocated
file and assembles nothing afterwards. Each request stays well under the cap
regardless of total file size, a dropped piece is retried on its own instead
of restarting the whole transfer, and progress is reported accurately.

If you later move to a Business plan or put the service on your LAN, raising
`MC_CHUNK_BYTES` reduces per-request overhead slightly. There is no need to.

---

## Configuration

Every setting is an environment variable, set in the systemd unit.

| Variable | Default | What it does |
| --- | --- | --- |
| `MC_DATA_DIR` | `/var/lib/mediaconvert` | Where uploads and outputs live |
| `MC_MAX_FILE_BYTES` | `8589934592` (8 GiB) | Largest accepted source file |
| `MC_CHUNK_BYTES` | `50331648` (48 MiB) | Upload piece size; keep under the CF cap |
| `MC_RETENTION_SECONDS` | `21600` (6 h) | How long finished files are kept |
| `MC_MAX_CONCURRENT_JOBS` | `2` | Simultaneous ffmpeg processes |
| `MC_JOB_TIMEOUT_SECONDS` | `14400` (4 h) | Hard limit on one conversion |
| `MC_FFMPEG_THREADS` | `0` (auto) | Threads per ffmpeg process |
| `MC_PASSWORD` | unset | Shared password; unset means no gate |
| `MC_COOKIE_INSECURE` | unset | Set to `1` only for plain-HTTP testing |
| `MC_MAX_GIF_SECONDS` | `60` | Longest clip accepted for GIF output |
| `MC_MAX_LINK_DURATION` | `10800` (3 h) | Longest media accepted from a link |
| `MC_LINK_ALLOWED_HOSTS` | unset (any public host) | Comma-separated host allowlist |
| `MC_LOG_LEVEL` | `INFO` | Python log level |

---

## Keeping yt-dlp working

This is the part that breaks. Sites change their players every few weeks and
an out-of-date `yt-dlp` fails with confusing extraction errors — the app
recognises those and says so in the error message.

`yt-dlp` is therefore **deliberately not pinned** in `requirements.txt`, and
`deploy/update-ytdlp.timer` upgrades it every Monday and restarts the
service. To update immediately:

```bash
sudo systemctl start update-ytdlp.service
```

Link fetching is optional. If `yt-dlp` is missing the rest of the app works
normally and the link tab explains what to install.

### Link fetching and the sites you point it at

The server downloads whatever URL you give it. Most video sites' terms of
service restrict downloading content you do not own or that is not offered
for download, so what you point this at is your call to make. The duration
cap and the optional `MC_LINK_ALLOWED_HOSTS` allowlist are there if you want
to narrow it.

User-supplied URLs are validated before use: only `http`/`https` are
accepted, and the hostname is resolved and rejected if it maps to a private,
loopback, link-local or otherwise internal address — so the link box cannot
be used to probe your homelab network from inside the container.

---

## Operating it

```bash
systemctl status video-converter
journalctl -u video-converter -f
curl -s localhost:8099/healthz
```

Each job logs the exact ffmpeg command it ran, which is the first thing to
look at when a conversion fails.

Jobs live in memory, so a restart forgets in-flight work; finished files on
disk are then cleaned up by the sweeper as orphans. Restart during a quiet
moment. The service runs with `ProtectSystem=strict` and a syscall filter,
with `/var/lib/mediaconvert` as its only writable path.

---

## Repository layout

```
app/
  main.py      HTTP API, chunked upload, auth gate
  jobs.py      job queue, ffmpeg execution, progress, cleanup
  convert.py   format catalogue, probing, ffmpeg plan building
  fetch.py     yt-dlp wrapper, URL validation
  static/      the single-page front end (no build step)
deploy/
  install.sh                     provisioning for Debian/Ubuntu
  video-converter.service        the service unit
  update-ytdlp.{service,timer}   weekly yt-dlp refresh
  cloudflared-config.example.yml tunnel ingress
```

No frontend toolchain: `index.html`, `app.js` and `style.css` are served as
written, so there is nothing to build or rebuild on deploy.

---

## Local development

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
MC_DATA_DIR=./data ./.venv/bin/uvicorn app.main:app --reload --port 8099
```

Then open <http://127.0.0.1:8099>. On macOS, Python may not find a CA bundle,
which makes `yt-dlp` fail with `CERTIFICATE_VERIFY_FAILED`; prefix the
command with `SSL_CERT_FILE=$(./.venv/bin/python -c 'import certifi;print(certifi.where())')`.
