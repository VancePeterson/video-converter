/* Video Converter — front end.
 * Uploads are sent as fixed-size chunks so no single request trips the
 * Cloudflare 100 MB body limit. Job state is polled while work is active.
 */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  config: null,
  file: null,
  linkInfo: null,
  jobs: new Map(),
  polling: null,
  uploading: false,
  // Jobs started from this page, and those whose file has already been
  // handed to the browser. Reloading the page must not re-download
  // everything still inside the retention window, so a job restored from
  // the server counts as already handled.
  ours: new Set(),
  saved: new Set(),
};

/* ----------------------------------------------------------------- utils */

function bytes(n) {
  if (!n && n !== 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n < 10 && i > 0 ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}

function clock(seconds) {
  if (!seconds || seconds < 0) return "";
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function showError(el, message) {
  el.textContent = message;
  el.hidden = !message;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  let body = null;
  try { body = await res.json(); } catch { /* empty body is fine */ }
  if (!res.ok) {
    throw new Error((body && body.detail) || `Request failed (${res.status})`);
  }
  return body;
}

/* ------------------------------------------------------------------ boot */

async function boot() {
  let cfg;
  try {
    cfg = await api("/api/config");
  } catch {
    document.body.innerHTML =
      "<p style='padding:3rem;text-align:center'>Cannot reach the converter service.</p>";
    return;
  }
  state.config = cfg;

  if (cfg.auth_required && !cfg.authenticated) {
    $("gate").hidden = false;
    $("gate-form").addEventListener("submit", onUnlock);
    return;
  }

  $("app").hidden = false;
  populateFormats();
  wireTabs();
  wireFilePanel();
  wireLinkPanel();

  $("drop-sub").textContent =
    `Up to ${bytes(cfg.max_file_bytes)} — sent in ${bytes(cfg.chunk_bytes)} pieces`;
  $("footer-retention").textContent =
    `Converted files are deleted automatically after ${clock(cfg.retention_seconds)}.`;

  if (!cfg.yt_dlp) {
    $("ytdlp-missing").hidden = false;
    $("link-btn").disabled = true;
    $("link-check").disabled = true;
  }

  await refreshJobs();
}

async function onUnlock(event) {
  event.preventDefault();
  const error = $("gate-error");
  showError(error, "");
  try {
    await api("/api/login", {
      method: "POST",
      body: JSON.stringify({ password: $("gate-password").value }),
    });
    location.reload();
  } catch (err) {
    showError(error, err.message);
  }
}

/* --------------------------------------------------------------- formats */

function populateFormats() {
  const groups = [
    ["Video", state.config.formats.filter((f) => f.kind === "video")],
    ["Audio", state.config.formats.filter((f) => f.kind === "audio")],
  ];

  for (const [selectId, noteId, preferred] of [
    ["file-target", "file-target-note", "mp4"],
    ["link-target", "link-target-note", "mp3"],
  ]) {
    const select = $(selectId);
    select.innerHTML = "";
    for (const [label, list] of groups) {
      const group = document.createElement("optgroup");
      group.label = label;
      for (const fmt of list) {
        const option = document.createElement("option");
        option.value = fmt.key;
        option.textContent = fmt.label;
        option.dataset.note = fmt.note || "";
        option.dataset.kind = fmt.kind;
        group.appendChild(option);
      }
      select.appendChild(group);
    }
    select.value = preferred;
    const note = $(noteId);
    const sync = () => {
      note.textContent = select.selectedOptions[0]?.dataset.note || "";
      if (selectId === "link-target") {
        const isAudio = select.selectedOptions[0]?.dataset.kind === "audio";
        // Pressing this starts a fetch on the server; the file reaches the
        // browser once that finishes. Saying "Download" here read as though
        // it saved straight away.
        $("link-btn").textContent = isAudio ? "Get the audio" : "Get the video";
      }
    };
    select.addEventListener("change", sync);
    sync();
  }
}

/* ------------------------------------------------------------------ tabs */

function wireTabs() {
  for (const tab of document.querySelectorAll(".tab")) {
    tab.addEventListener("click", () => {
      for (const other of document.querySelectorAll(".tab")) {
        const on = other === tab;
        other.classList.toggle("active", on);
        other.setAttribute("aria-selected", String(on));
        $(other.dataset.panel).hidden = !on;
      }
    });
  }
}

/* ------------------------------------------------------------ file panel */

function wireFilePanel() {
  const drop = $("drop");
  const input = $("file-input");

  drop.addEventListener("click", () => input.click());
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); }
  });
  input.addEventListener("change", () => {
    if (input.files.length) selectFile(input.files[0]);
  });

  for (const type of ["dragenter", "dragover"]) {
    drop.addEventListener(type, (e) => {
      e.preventDefault();
      drop.classList.add("hot");
    });
  }
  for (const type of ["dragleave", "drop"]) {
    drop.addEventListener(type, (e) => {
      e.preventDefault();
      drop.classList.remove("hot");
    });
  }
  drop.addEventListener("drop", (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (file) selectFile(file);
  });

  $("clear-file").addEventListener("click", clearFile);
  $("convert-btn").addEventListener("click", startConversion);
}

function selectFile(file) {
  showError($("file-error"), "");

  const max = state.config.max_file_bytes;
  if (file.size > max) {
    showError($("file-error"),
      `That file is ${bytes(file.size)}. The limit is ${bytes(max)}.`);
    return;
  }

  const dot = file.name.lastIndexOf(".");
  const ext = dot >= 0 ? file.name.slice(dot).toLowerCase() : "";
  if (ext && !state.config.accepted_extensions.includes(ext)) {
    showError($("file-error"), `${ext} files are not accepted.`);
    return;
  }

  state.file = file;
  $("drop").hidden = true;
  $("file-chosen").hidden = false;
  $("chosen-name").textContent = file.name;

  const chunks = Math.max(1, Math.ceil(file.size / state.config.chunk_bytes));
  $("chosen-meta").textContent =
    `${bytes(file.size)}${chunks > 1 ? ` — uploads in ${chunks} pieces` : ""}`;

  // A .mov almost always means "give me an .mp4".
  if (ext === ".mov") $("file-target").value = "mp4";
  $("file-target").dispatchEvent(new Event("change"));
  $("convert-btn").disabled = false;
}

function clearFile() {
  state.file = null;
  $("file-input").value = "";
  $("drop").hidden = false;
  $("file-chosen").hidden = true;
  $("convert-btn").disabled = true;
  showError($("file-error"), "");
}

function uploadChunk(uploadId, index, blob, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api/uploads/${uploadId}/chunk/${index}`, true);
    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable) onProgress(e.loaded);
    });
    xhr.addEventListener("load", () => {
      if (xhr.status >= 200 && xhr.status < 300) return resolve();
      let detail = `Upload failed (${xhr.status})`;
      try { detail = JSON.parse(xhr.responseText).detail || detail; } catch {}
      reject(new Error(detail));
    });
    xhr.addEventListener("error", () =>
      reject(new Error("The connection dropped mid-upload.")));
    xhr.addEventListener("abort", () => reject(new Error("Upload cancelled.")));
    xhr.send(blob);
  });
}

async function startConversion() {
  if (!state.file || state.uploading) return;

  const file = state.file;
  const error = $("file-error");
  showError(error, "");
  state.uploading = true;
  $("convert-btn").disabled = true;
  $("convert-btn").textContent = "Uploading…";
  $("upload-progress").hidden = false;

  const bar = $("upload-bar");
  const label = $("upload-label");

  try {
    const start = await api("/api/uploads", {
      method: "POST",
      body: JSON.stringify({ filename: file.name, size: file.size }),
    });

    const chunkSize = start.chunk_bytes;
    const total = start.chunk_count;
    let sentBefore = 0;

    for (let i = 0; i < total; i++) {
      const slice = file.slice(i * chunkSize, Math.min((i + 1) * chunkSize, file.size));
      // Retry a failed chunk twice before giving up on the whole upload.
      let lastError = null;
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          await uploadChunk(start.upload_id, i, slice, (loaded) => {
            const done = sentBefore + loaded;
            const pct = Math.min(100, (done / file.size) * 100);
            bar.style.width = `${pct}%`;
            label.textContent =
              `Uploading ${bytes(done)} of ${bytes(file.size)}` +
              (total > 1 ? ` — piece ${i + 1} of ${total}` : "");
          });
          lastError = null;
          break;
        } catch (err) {
          lastError = err;
          if (attempt < 2) await new Promise((r) => setTimeout(r, 800 * (attempt + 1)));
        }
      }
      if (lastError) throw lastError;
      sentBefore += slice.size;
    }

    bar.style.width = "100%";
    label.textContent = "Upload finished, queueing conversion…";

    const heightValue = $("file-height").value;
    const job = await api(`/api/uploads/${start.upload_id}/complete`, {
      method: "POST",
      body: JSON.stringify({
        target: $("file-target").value,
        quality: $("file-quality").value,
        keep_codecs: $("keep-codecs").checked,
        max_height: heightValue ? Number(heightValue) : null,
        strip_audio: $("strip-audio").checked,
      }),
    });

    trackJob(job);
    clearFile();
    $("upload-progress").hidden = true;
    bar.style.width = "0%";
  } catch (err) {
    showError(error, err.message);
    $("upload-progress").hidden = true;
    bar.style.width = "0%";
  } finally {
    state.uploading = false;
    $("convert-btn").textContent = "Convert";
    $("convert-btn").disabled = !state.file;
  }
}

/* ------------------------------------------------------------ link panel */

function wireLinkPanel() {
  $("link-check").addEventListener("click", inspectLink);
  $("link-btn").addEventListener("click", startLinkJob);
  $("link-url").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); startLinkJob(); }
  });
  $("link-url").addEventListener("input", () => {
    state.linkInfo = null;
    $("link-preview").hidden = true;
    showError($("link-error"), "");
  });
}

async function inspectLink() {
  const url = $("link-url").value.trim();
  if (!url) return;
  const error = $("link-error");
  showError(error, "");
  $("link-check").disabled = true;
  $("link-check").textContent = "Checking…";
  try {
    const info = await api("/api/links/inspect", {
      method: "POST",
      body: JSON.stringify({ url }),
    });
    state.linkInfo = info;
    $("link-title").textContent = info.title;
    const parts = [info.source];
    if (info.uploader) parts.push(info.uploader);
    if (info.duration) parts.push(clock(info.duration));
    $("link-meta").textContent = parts.filter(Boolean).join(" · ");
    const thumb = $("link-thumb");
    if (info.thumbnail) { thumb.src = info.thumbnail; thumb.hidden = false; }
    else thumb.hidden = true;
    $("link-preview").hidden = false;
  } catch (err) {
    showError(error, err.message);
  } finally {
    $("link-check").disabled = false;
    $("link-check").textContent = "Check";
  }
}

async function startLinkJob() {
  const url = $("link-url").value.trim();
  const error = $("link-error");
  showError(error, "");
  if (!url) {
    showError(error, "Paste a link first.");
    return;
  }

  const button = $("link-btn");
  const original = button.textContent;
  button.disabled = true;
  button.textContent = "Resolving…";
  try {
    const job = await api("/api/links", {
      method: "POST",
      body: JSON.stringify({
        url,
        target: $("link-target").value,
        quality: $("link-quality").value,
      }),
    });
    trackJob(job);
    $("link-url").value = "";
    $("link-preview").hidden = true;
    state.linkInfo = null;
  } catch (err) {
    showError(error, err.message);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
}

/* ------------------------------------------------------------------ jobs */

function trackJob(job) {
  state.ours.add(job.id);
  state.jobs.set(job.id, job);
  renderJobs();
  startPolling();
  // A job that is somehow finished already would never be seen by the
  // poller, which stops as soon as nothing is active.
  saveFinishedJobs();
}

/* Hand a finished file straight to the browser's download manager.

   The server streams it from disk, so this is a direct transfer to the
   client; nothing is buffered anywhere in between. Only jobs started in
   this page are auto-saved, and only once each. The Download button
   stays on the card as a fallback, because a browser may decline a
   programmatic download that it did not tie to a click. */
function saveFinishedJobs() {
  for (const job of state.jobs.values()) {
    if (job.status !== "done") continue;
    if (!state.ours.has(job.id) || state.saved.has(job.id)) continue;
    state.saved.add(job.id);

    const a = document.createElement("a");
    a.href = `/download/${job.id}`;
    a.download = job.download_name || "";
    a.rel = "noopener";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => a.remove(), 0);
  }
}

async function refreshJobs() {
  try {
    const data = await api("/api/jobs");
    state.jobs = new Map(data.jobs.map((j) => [j.id, j]));
    // Anything already on the server when the page loaded was not started
    // here, so it must not download itself.
    for (const job of state.jobs.values()) {
      if (!state.ours.has(job.id)) state.saved.add(job.id);
    }
    renderJobs();
    startPolling();
  } catch { /* the list is non-critical */ }
}

function activeJobs() {
  return [...state.jobs.values()].filter(
    (j) => j.status === "queued" || j.status === "running" || j.status === "fetching"
  );
}

function startPolling() {
  if (state.polling) return;
  state.polling = setInterval(async () => {
    const active = activeJobs();
    if (!active.length) {
      clearInterval(state.polling);
      state.polling = null;
      return;
    }
    await Promise.all(active.map(async (job) => {
      try {
        const fresh = await api(`/api/jobs/${job.id}`);
        state.jobs.set(fresh.id, fresh);
      } catch { state.jobs.delete(job.id); }
    }));
    renderJobs();
    saveFinishedJobs();
  }, 900);
}

const STATUS_LABEL = {
  queued: "Queued",
  fetching: "Downloading",
  running: "Converting",
  done: "Ready",
  error: "Failed",
  cancelled: "Cancelled",
};

function renderJobs() {
  const list = $("job-list");
  const jobs = [...state.jobs.values()];
  $("jobs-heading").hidden = jobs.length === 0;
  list.innerHTML = "";

  for (const job of jobs) {
    const card = document.createElement("div");
    card.className = "job";

    const top = document.createElement("div");
    top.className = "job-top";

    const left = document.createElement("div");
    const name = document.createElement("div");
    name.className = "job-name";
    name.textContent = job.status === "done" ? job.download_name : job.source_name;
    left.appendChild(name);

    const sub = document.createElement("div");
    sub.className = "job-sub";
    const bits = [];
    if (job.source_kind === "link") bits.push("from a link");
    if (job.source_bytes) bits.push(bytes(job.source_bytes));
    if (job.status === "done" && job.output_bytes) {
      bits.push(`→ ${bytes(job.output_bytes)}`);
      if (job.source_bytes > 0) {
        const delta = Math.round((1 - job.output_bytes / job.source_bytes) * 100);
        if (delta >= 5) bits.push(`${delta}% smaller`);
        else if (delta <= -5) bits.push(`${-delta}% larger`);
      }
    }
    if (job.duration) bits.push(clock(job.duration));
    sub.textContent = bits.join(" · ");
    if (sub.textContent) left.appendChild(sub);

    const badge = document.createElement("span");
    badge.className = `job-status ${job.status}`;
    badge.textContent = STATUS_LABEL[job.status] || job.status;

    top.append(left, badge);
    card.appendChild(top);

    if (job.status === "running" || job.status === "fetching" || job.status === "queued") {
      const bar = document.createElement("div");
      bar.className = "bar";
      const fill = document.createElement("div");
      fill.className = "bar-fill";
      // No duration known yet means no meaningful percentage.
      if (job.status === "queued" || (!job.progress && !job.duration)) {
        fill.classList.add("indeterminate");
      } else {
        fill.style.width = `${Math.max(2, job.progress * 100)}%`;
      }
      bar.appendChild(fill);
      card.appendChild(bar);

      const label = document.createElement("p");
      label.className = "upload-label";
      const pieces = [];
      if (job.summary) pieces.push(job.summary);
      if (job.progress > 0) pieces.push(`${Math.round(job.progress * 100)}%`);
      if (job.speed) pieces.push(job.speed);
      if (job.eta) pieces.push(`about ${clock(job.eta)} left`);
      label.textContent = pieces.join(" · ");
      card.appendChild(label);
    }

    if (job.status === "done") {
      if (job.remux_only) {
        const fast = document.createElement("div");
        fast.className = "job-remux";
        fast.textContent = `✓ ${job.summary}`;
        card.appendChild(fast);
      } else if (job.summary) {
        const done = document.createElement("div");
        done.className = "job-sub";
        done.textContent = `${job.summary} Took ${clock(job.elapsed)}.`;
        card.appendChild(done);
      }

      const actions = document.createElement("div");
      actions.className = "job-actions";
      const link = document.createElement("a");
      link.className = "download";
      link.href = `/download/${job.id}`;
      link.textContent = "Download";
      link.setAttribute("download", job.download_name);
      actions.appendChild(link);

      const remove = document.createElement("button");
      remove.className = "ghost";
      remove.type = "button";
      remove.textContent = "Delete now";
      remove.addEventListener("click", () => removeJob(job.id));
      actions.appendChild(remove);
      card.appendChild(actions);

      if (job.expires_in) {
        const expiry = document.createElement("div");
        expiry.className = "job-sub";
        expiry.style.marginTop = ".6rem";
        expiry.textContent = `Deleted automatically in ${clock(job.expires_in)}.`;
        card.appendChild(expiry);
      }
    }

    if (job.status === "error") {
      const msg = document.createElement("div");
      msg.className = "job-error";
      msg.textContent = job.error || "Something went wrong.";
      card.appendChild(msg);

      const actions = document.createElement("div");
      actions.className = "job-actions";
      const dismiss = document.createElement("button");
      dismiss.className = "ghost";
      dismiss.type = "button";
      dismiss.textContent = "Dismiss";
      dismiss.addEventListener("click", () => removeJob(job.id));
      actions.appendChild(dismiss);
      card.appendChild(actions);
    }

    list.appendChild(card);
  }
}

async function removeJob(id) {
  state.jobs.delete(id);
  renderJobs();
  try { await api(`/api/jobs/${id}`, { method: "DELETE" }); } catch {}
}

boot();
