"""Self-contained HTML/CSS/JS views for light-beam web interfaces.

Zero external CDN dependencies so every view works 100% offline in air-gapped
environments:
  - Sender Monitor Display (fullscreen 1080p frame carousel + SSE sync)
  - Camera Capture Client (synced auto-beam, air-gap stability auto-snap, manual snap, client-side ZIP export)
  - Unpack / Unzip App (upload photos or snapshot ZIPs, view decoded tree, download restored files ZIP)
"""

from __future__ import annotations

import sys
from pathlib import Path


def get_static_dir() -> Path:
    """Resolve bundled static assets cleanly in both editable and PyInstaller --onefile runs."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "light_beam" / "static"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "static"


BASE_CSS = """
:root {
  --bg: #0b1120;
  --surface: #111827;
  --surface-2: #1e293b;
  --border: #334155;
  --text: #f8fafc;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --accent-2: #22c55e;
  --warn: #f59e0b;
  --danger: #ef4444;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg); color: var(--text);
  font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  line-height: 1.5; min-height: 100vh;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.nav {
  display: flex; align-items: center; justify-content: space-between;
  padding: 12px 20px; background: var(--surface); border-bottom: 1px solid var(--border);
  gap: 12px; flex-wrap: wrap;
}
.brand { font-weight: 700; letter-spacing: 0.04em; color: var(--text); display: flex; align-items: center; gap: 8px; }
.brand-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--accent); display: inline-block; }
.nav-links { display: flex; gap: 14px; font-size: 14px; }
.nav-links a.active { color: var(--text); font-weight: 600; border-bottom: 2px solid var(--accent); padding-bottom: 2px; }
.container { max-width: 1040px; margin: 0 auto; padding: 24px 18px 48px; }
.card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 12px; padding: 18px; margin-bottom: 18px;
}
.btn {
  background: var(--surface-2); color: var(--text); border: 1px solid var(--border);
  padding: 9px 16px; border-radius: 8px; cursor: pointer; font-size: 14px; font-weight: 500;
  display: inline-flex; align-items: center; gap: 6px; transition: background 0.15s;
}
.btn:hover:not(:disabled) { background: #334155; }
.btn:disabled { opacity: 0.45; cursor: not-allowed; }
.btn-primary { background: #0284c7; border-color: #0369a1; }
.btn-primary:hover:not(:disabled) { background: #0369a1; }
.btn-success { background: #16a34a; border-color: #15803d; }
.btn-success:hover:not(:disabled) { background: #15803d; }
.btn-danger { background: #b91c1c; border-color: #991b1b; }
.btn-danger:hover:not(:disabled) { background: #991b1b; }
input, select {
  background: #0f172a; color: var(--text); border: 1px solid var(--border);
  padding: 8px 10px; border-radius: 8px; font-size: 14px;
}
.muted { color: var(--muted); font-size: 13px; }
.badge {
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 12px; font-weight: 600;
}
.badge-ok { background: rgba(34,197,94,0.18); color: #4ade80; }
.badge-warn { background: rgba(245,158,11,0.18); color: #fbbf24; }
.badge-err { background: rgba(239,68,68,0.18); color: #f87171; }
.row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
"""


def render_studio_html() -> str:
    """Unified Desktop Studio & Web Hub: pick files/folders, configure beaming, pair phones, export video."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>light-beam — Optical Transfer Studio</title>
<style>
{BASE_CSS}
.studio-grid {{ display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(260px, 0.9fr); gap: 18px; margin-top: 16px; }}
.tools-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 18px; margin-top: 4px; }}
.hero {{ padding: 6px 0 4px; display: flex; justify-content: space-between; align-items: flex-end; gap: 12px; flex-wrap: wrap; }}
.hero h1 {{ font-size: 24px; margin-bottom: 4px; }}
.card h2 {{ font-size: 17px; margin-bottom: 8px; }}
.card p {{ color: var(--muted); font-size: 13px; margin-bottom: 12px; }}
.form-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin: 12px 0; }}
.field {{ display: flex; flex-direction: column; gap: 4px; min-width: 0; }}
.field label {{ font-size: 12px; color: var(--muted); }}
.field input, .field select {{ width: 100%; }}
.path-row {{ display: flex; gap: 8px; align-items: stretch; }}
.path-row input {{ flex: 1 1 auto; min-width: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }}
.mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}
.qr-box {{
  background: #fff; border-radius: 10px; padding: 10px; display: inline-flex;
  align-items: center; justify-content: center; margin: 8px 0;
}}
.qr-box img {{ width: 164px; height: 164px; image-rendering: pixelated; display: block; }}
.url-pill {{
  background: #0f172a; border: 1px solid var(--border); border-radius: 8px;
  padding: 6px 10px; display: flex; align-items: center; justify-content: space-between;
  gap: 8px; margin-bottom: 8px; overflow: hidden;
}}
.url-pill code {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; color: var(--accent); }}
.active-banner {{
  background: rgba(34,197,94,0.12); border: 1px solid rgba(34,197,94,0.35);
  border-radius: 10px; padding: 10px 14px; margin-bottom: 14px;
  display: none; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
}}
@media (max-width: 820px) {{
  .studio-grid {{ grid-template-columns: 1fr; }}
}}
</style>
</head>
<body>
  <nav class="nav">
    <div class="brand"><span class="brand-dot"></span>LIGHT-BEAM STUDIO</div>
    <div class="nav-links">
      <a href="/?studio=1" class="active">Beam Studio</a>
      <a href="/capture">Camera Capture (WASM)</a>
      <a href="/unpack">Unzip Photos / Video</a>
    </div>
  </nav>

  <main class="container">
    <div class="hero">
      <div>
        <h1>Optical Air-Gap File Transfer</h1>
        <p class="muted">Select a codebase or file to beam at high FPS, export a playable video, or receive captures over LAN.</p>
      </div>
      <span id="lan-badge" class="badge badge-ok mono">Server Ready</span>
    </div>

    <div class="active-banner" id="active-banner">
      <div>
        <strong id="active-title">Active Beam Ready</strong>
        <div class="muted mono" id="active-meta"></div>
      </div>
      <div class="row">
        <a class="btn btn-success" href="/">Open Fullscreen Player &rarr;</a>
        <button class="btn btn-danger" type="button" id="unload-btn">Unload</button>
      </div>
    </div>

    <div class="studio-grid">
      <div class="card">
        <h2>1. Beam a File or Codebase</h2>
        <p>Automatically excludes <code>.gitignore</code> entries inside Git repositories, pre-renders frames in parallel, and adds inter-frame Reed-Solomon repair parity.</p>

        <div class="field">
          <label for="beam-path">Project Folder or File Path</label>
          <div class="path-row">
            <input id="beam-path" type="text" placeholder="e.g. D:\\Projects\\my-repo or ./src/app.py" />
            <button class="btn" type="button" id="browse-folder-btn" style="display:none;">Folder...</button>
            <button class="btn" type="button" id="browse-file-btn" style="display:none;">File...</button>
          </div>
        </div>

        <div class="form-grid">
          <div class="field">
            <label for="beam-mode">Packaging Mode</label>
            <select id="beam-mode">
              <option value="archive" selected>Archive (.tar.gz — fastest)</option>
              <option value="per-file">Per-File (individual metadata)</option>
            </select>
          </div>
          <div class="field">
            <label for="beam-profile">Density Profile</label>
            <select id="beam-profile">
              <option value="robust">Robust (8px/mod, 2 RS tiles)</option>
              <option value="balanced" selected>Balanced (7px/mod, 1 RS tile)</option>
              <option value="dense">Dense (5px/mod, max speed)</option>
            </select>
          </div>
          <div class="field">
            <label for="beam-interval">Playback Speed</label>
            <select id="beam-interval">
              <option value="100">0.10s (10 fps)</option>
              <option value="125">0.125s (8 fps)</option>
              <option value="150">0.15s (6.7 fps)</option>
              <option value="200" selected>0.20s (5 fps)</option>
              <option value="250">0.25s (4 fps)</option>
              <option value="500">0.50s (2 fps)</option>
              <option value="1000">1.0s (1 fps)</option>
              <option value="2000">2.0s (0.5 fps)</option>
            </select>
          </div>
          <div class="field">
            <label for="beam-repair">Inter-Frame Repair (LBR1)</label>
            <select id="beam-repair">
              <option value="0.25" selected>+25% Repair (Recommended)</option>
              <option value="0.5">+50% High Resilience</option>
              <option value="0.15">+15% Light</option>
              <option value="0">Disabled (0%)</option>
            </select>
          </div>
        </div>

        <div class="row" style="margin-bottom:14px;">
          <label class="muted" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input type="checkbox" id="beam-autoplay" checked /> Autoplay
          </label>
          <label class="muted" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input type="checkbox" id="beam-loop" checked /> Loop
          </label>
          <label class="muted" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input type="checkbox" id="beam-gitignore" checked /> Respect .gitignore
          </label>
        </div>

        <div class="row">
          <button class="btn btn-primary" type="button" id="start-beam-btn">Start Beaming &rarr;</button>
          <button class="btn" type="button" id="export-video-btn">Export Video (.mp4)</button>
        </div>
        <div id="beam-status" class="muted mono" style="margin-top:10px;"></div>
      </div>

      <div class="card">
        <h2>2. Connect Phone / Remote Client</h2>
        <p>This app hosts the live server. Scan with your phone camera to open <code>/capture</code> or point the Android app at the LAN address below to control playback.</p>
        <div style="text-align:center;">
          <div class="qr-box"><img id="pairing-qr" src="/api/pairing-qr.png?target=capture" alt="LAN pairing QR code" /></div>
        </div>
        <div class="url-pill">
          <code id="lan-capture-url">Loading LAN URL...</code>
          <button class="btn" type="button" id="copy-capture-btn" style="padding:4px 8px;font-size:12px;">Copy</button>
        </div>
        <div class="url-pill">
          <code id="lan-base-url">Loading server URL...</code>
          <button class="btn" type="button" id="copy-base-btn" style="padding:4px 8px;font-size:12px;">Copy</button>
        </div>
      </div>
    </div>

    <div class="tools-grid">
      <div class="card">
        <h2>Camera Capture Client (Offline WASM)</h2>
        <p>Point your phone or webcam at a monitor displaying <code>light-beam</code>. Runs 60 Hz video-stream capture with live on-device WASM QR/RS decoding and automatic early stop.</p>
        <a class="btn btn-primary" href="/capture">Open Camera Capture &rarr;</a>
      </div>
      <div class="card">
        <h2>Unzip Photos or Recorded Video</h2>
        <p>Drop camera photos, a 30/60fps <code>.mp4</code>/<code>.mov</code> video, or a snapshot <code>.zip</code>. Decodes in parallel with inter-frame RS repair and SHA-256 verification.</p>
        <a class="btn btn-success" href="/unpack">Open Image / Video Unzipper &rarr;</a>
      </div>
    </div>
  </main>

<script>
const beamPathInput = document.getElementById("beam-path");
const browseFolderBtn = document.getElementById("browse-folder-btn");
const browseFileBtn = document.getElementById("browse-file-btn");
const beamMode = document.getElementById("beam-mode");
const beamProfile = document.getElementById("beam-profile");
const beamInterval = document.getElementById("beam-interval");
const beamRepair = document.getElementById("beam-repair");
const beamAutoplay = document.getElementById("beam-autoplay");
const beamLoop = document.getElementById("beam-loop");
const beamGitignore = document.getElementById("beam-gitignore");
const startBeamBtn = document.getElementById("start-beam-btn");
const exportVideoBtn = document.getElementById("export-video-btn");
const beamStatus = document.getElementById("beam-status");
const activeBanner = document.getElementById("active-banner");
const activeTitle = document.getElementById("active-title");
const activeMeta = document.getElementById("active-meta");
const unloadBtn = document.getElementById("unload-btn");
const lanBadge = document.getElementById("lan-badge");
const lanCaptureUrl = document.getElementById("lan-capture-url");
const lanBaseUrl = document.getElementById("lan-base-url");
const copyCaptureBtn = document.getElementById("copy-capture-btn");
const copyBaseBtn = document.getElementById("copy-base-btn");

function enableNativePickersIfDesktop() {{
  if (window.pywebview && window.pywebview.api) {{
    browseFolderBtn.style.display = "inline-flex";
    browseFileBtn.style.display = "inline-flex";
  }}
}}
window.addEventListener("pywebviewready", enableNativePickersIfDesktop);
enableNativePickersIfDesktop();

browseFolderBtn.onclick = async () => {{
  if (!window.pywebview || !window.pywebview.api || !window.pywebview.api.pick_folder) return;
  const picked = await window.pywebview.api.pick_folder();
  if (picked) beamPathInput.value = picked;
}};

browseFileBtn.onclick = async () => {{
  if (!window.pywebview || !window.pywebview.api || !window.pywebview.api.pick_files) return;
  const picked = await window.pywebview.api.pick_files();
  if (picked && picked.length) beamPathInput.value = picked[0];
}};

async function copyText(text, btn) {{
  try {{
    await navigator.clipboard.writeText(text);
    const prev = btn.textContent;
    btn.textContent = "Copied";
    setTimeout(() => {{ btn.textContent = prev; }}, 1200);
  }} catch (_) {{}}
}}
copyCaptureBtn.onclick = () => copyText(lanCaptureUrl.textContent, copyCaptureBtn);
copyBaseBtn.onclick = () => copyText(lanBaseUrl.textContent, copyBaseBtn);

async function refreshStatus() {{
  try {{
    const resp = await fetch("/api/network-info");
    if (!resp.ok) return;
    const info = await resp.json();
    lanBadge.textContent = info.base_url;
    lanCaptureUrl.textContent = info.capture_url;
    lanBaseUrl.textContent = info.base_url;
    if (info.source_inputs && info.source_inputs.length && !beamPathInput.value) {{
      beamPathInput.value = info.source_inputs[0];
    }}
    if (info.has_beam) {{
      const mResp = await fetch("/api/manifest");
      if (mResp.ok) {{
        const mf = await mResp.json();
        activeBanner.style.display = "flex";
        activeTitle.textContent = `Active Beam: Set ${{mf.batch_id}} (${{mf.mode}}, ${{mf.profile}})`;
        activeMeta.textContent =
          `${{mf.source_file_count}} file(s) · ${{mf.source_frame_count}} source + ${{mf.repair_frame_count}} repair = ${{mf.total_frames}} frame(s)`;
      }}
    }} else {{
      activeBanner.style.display = "none";
    }}
  }} catch (_) {{}}
}}

function gatherBeamPayload() {{
  const raw = beamPathInput.value.trim();
  if (!raw) throw new Error("Enter or select a folder or file path first.");
  return {{
    inputs: [raw],
    mode: beamMode.value,
    profile: beamProfile.value,
    interval_ms: Number(beamInterval.value),
    repair_ratio: Number(beamRepair.value),
    autoplay: beamAutoplay.checked,
    loop: beamLoop.checked,
    use_gitignore: beamGitignore.checked,
    prerender: true,
  }};
}}

startBeamBtn.onclick = async () => {{
  let payload;
  try {{ payload = gatherBeamPayload(); }} catch (e) {{ beamStatus.textContent = e.message; return; }}
  startBeamBtn.disabled = true;
  beamStatus.textContent = "Planning beam & starting parallel PNG pre-render...";
  try {{
    const resp = await fetch("/api/beam/load", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(payload),
    }});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || `HTTP ${{resp.status}}`);
    window.location.href = "/";
  }} catch (err) {{
    beamStatus.textContent = `Failed to load beam: ${{err.message}}`;
    startBeamBtn.disabled = false;
  }}
}};

exportVideoBtn.onclick = async () => {{
  let payload;
  try {{ payload = gatherBeamPayload(); }} catch (e) {{ beamStatus.textContent = e.message; return; }}
  let outPath = "";
  if (window.pywebview && window.pywebview.api && window.pywebview.api.pick_save_video) {{
    outPath = await window.pywebview.api.pick_save_video();
  }} else {{
    outPath = window.prompt("Destination video path (.mp4 or .avi):", "light_beam_export.mp4") || "";
  }}
  if (!outPath.trim()) return;

  exportVideoBtn.disabled = true;
  beamStatus.textContent = `Exporting video to ${{outPath}}...`;
  try {{
    const fps = Math.max(0.5, Math.min(60, 1000 / Number(beamInterval.value)));
    const resp = await fetch("/api/beam/export-video", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{
        output_path: outPath.trim(),
        inputs: payload.inputs,
        mode: payload.mode,
        profile: payload.profile,
        repair_ratio: payload.repair_ratio,
        use_gitignore: payload.use_gitignore,
        fps,
        loops: 2,
      }}),
    }});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || `HTTP ${{resp.status}}`);
    beamStatus.textContent =
      `Exported ${{data.output_path}} (${{data.encoder}}, ${{data.total_unique_frames}} frames x ${{data.loops}} loops @ ${{data.fps.toFixed(1)}}fps, ${{data.file_size.toLocaleString()}} B)`;
  }} catch (err) {{
    beamStatus.textContent = `Video export error: ${{err.message}}`;
  }} finally {{
    exportVideoBtn.disabled = false;
  }}
}};

unloadBtn.onclick = async () => {{
  await fetch("/api/beam/unload", {{ method: "POST" }});
  refreshStatus();
}};

refreshStatus();
</script>
</body>
</html>
"""


def render_sender_html() -> str:
    """Fullscreen 1080p Monitor Beam Player synced via SSE to /api/control."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>light-beam Sender Display</title>
<style>
{BASE_CSS}
html, body {{ width: 100%; height: 100%; overflow: hidden; background: #000; }}
body {{ display: flex; flex-direction: column; }}
#stage {{
  flex: 1 1 auto; min-height: 0; width: 100%;
  display: flex; align-items: center; justify-content: center;
  background: #000; overflow: hidden;
}}
#beam-canvas {{
  max-width: 100%; max-height: 100%; width: auto; height: auto;
  object-fit: contain; image-rendering: pixelated; background: #fff;
  display: block;
}}
#hud {{
  flex: 0 0 auto; width: 100%;
  background: rgba(15, 23, 42, 0.96);
  border-top: 1px solid #334155;
  display: flex; flex-direction: column;
  z-index: 20;
}}
#hud.hidden {{ display: none; }}
.progress-track {{ width: 100%; height: 2px; background: #1e293b; overflow: hidden; }}
.progress-fill {{ height: 100%; background: var(--accent); width: 0%; transition: width 0.08s linear; }}
.hud-bar {{
  display: flex; align-items: center; justify-content: space-between;
  gap: 8px; padding: 5px 10px; min-height: 36px; flex-wrap: nowrap;
}}
.hud-group {{ display: flex; align-items: center; gap: 6px; min-width: 0; }}
.hud-info {{ flex: 1 1 auto; min-width: 0; }}
#hud .btn {{ padding: 3px 8px; font-size: 12px; border-radius: 6px; gap: 4px; white-space: nowrap; }}
#hud select {{ padding: 2px 6px; font-size: 12px; border-radius: 6px; }}
#file-select {{ max-width: 180px; }}
#file-label {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 24vw; font-size: 12px; }}
#frame-counter {{ white-space: nowrap; font-size: 12px; }}
#hud .badge {{ font-size: 11px; padding: 1px 6px; white-space: nowrap; }}
#hud label.muted {{ font-size: 12px; white-space: nowrap; }}
.mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}
@media (max-width: 900px) {{
  .hud-bar {{ flex-wrap: wrap; }}
  #file-label {{ max-width: 45vw; }}
}}
</style>
</head>
<body>
  <div id="stage">
    <canvas id="beam-canvas" width="1920" height="1080" aria-label="light-beam 1080p frame"></canvas>
  </div>

  <div id="hud">
    <div class="progress-track"><div class="progress-fill" id="progress-fill"></div></div>
    <div class="hud-bar">
      <div class="hud-group hud-info">
        <span class="badge badge-ok" id="status-badge">READY</span>
        <strong id="file-label" class="mono">Loading...</strong>
        <span id="frame-counter" class="muted mono"></span>
        <select id="file-select" title="Jump to file"></select>
      </div>
      <div class="hud-group">
        <button class="btn" id="prev-btn" title="Previous frame (Left Arrow)">&larr;</button>
        <button class="btn btn-primary" id="play-btn" title="Play / Pause (Space)">Play</button>
        <button class="btn" id="next-btn" title="Next frame (Right Arrow)">&rarr;</button>
        <select id="interval-select" title="Client-side swap interval">
          <option value="80">0.08s (12.5fps)</option>
          <option value="100">0.10s (10fps)</option>
          <option value="125">0.125s (8fps)</option>
          <option value="150">0.15s (6.7fps)</option>
          <option value="200" selected>0.20s (5fps)</option>
          <option value="250">0.25s (4fps)</option>
          <option value="333">0.33s (3fps)</option>
          <option value="500">0.50s (2fps)</option>
          <option value="1000">1.0s (1fps)</option>
          <option value="2000">2.0s</option>
          <option value="3000">3.0s</option>
        </select>
        <label class="muted" style="display:flex;align-items:center;gap:4px;cursor:pointer;" title="Loop playback">
          <input type="checkbox" id="loop-check" checked /> Loop
        </label>
      </div>
      <div class="hud-group">
        <a class="btn" href="/?studio=1" title="Open Studio / Change Project">Studio</a>
        <a class="btn" href="/capture" target="_blank" title="Open Capture Client">Capture</a>
        <a class="btn" href="/unpack" target="_blank" title="Open Unzip App">Unzip</a>
        <button class="btn" id="fs-btn" title="Toggle Fullscreen (F)">Fullscreen</button>
      </div>
    </div>
  </div>

<script>
const canvasEl = document.getElementById("beam-canvas");
const ctx = canvasEl.getContext("2d", {{ alpha: false }});
const hudEl = document.getElementById("hud");
const statusBadge = document.getElementById("status-badge");
const fileLabel = document.getElementById("file-label");
const frameCounter = document.getElementById("frame-counter");
const progressFill = document.getElementById("progress-fill");
const playBtn = document.getElementById("play-btn");
const prevBtn = document.getElementById("prev-btn");
const nextBtn = document.getElementById("next-btn");
const fsBtn = document.getElementById("fs-btn");
const fileSelect = document.getElementById("file-select");
const intervalSelect = document.getElementById("interval-select");
const loopCheck = document.getElementById("loop-check");

const PREFETCH_AHEAD = 5;
const MAX_BLOB_CACHE = 500;

let manifest = null;
let currentIndex = 0;
let playing = false;
let loopEnabled = true;
let intervalMs = 200;
let cacheReady = false;
let cacheRendered = 0;
let cacheTotal = 0;
let lastServerRevision = -1;
let lastSwapTs = 0;
let rafId = null;
let hideHudTimer = null;

// Compressed PNG blob cache (for zero-HTTP-latency loop repeats) + bounded sliding ImageBitmap buffer
const blobCache = new Map();       // idx -> Blob
const bitmapCache = new Map();     // idx -> ImageBitmap
const inflightBitmaps = new Map(); // idx -> Promise<ImageBitmap>

function showHudTemporarily() {{
  hudEl.classList.remove("hidden");
  clearTimeout(hideHudTimer);
  hideHudTimer = setTimeout(() => {{
    if (document.fullscreenElement || playing) {{
      hudEl.classList.add("hidden");
    }}
  }}, 3000);
}}

function setIntervalOption(ms) {{
  intervalMs = Math.max(50, Number(ms) || 200);
  const valStr = String(intervalMs);
  if (![...intervalSelect.options].some(o => o.value === valStr)) {{
    const opt = document.createElement("option");
    opt.value = valStr;
    const fps = (1000 / intervalMs).toFixed(1);
    opt.textContent = `${{(intervalMs / 1000).toFixed(2)}}s (${{fps}}fps)`;
    intervalSelect.appendChild(opt);
  }}
  intervalSelect.value = valStr;
}}

async function loadBitmap(idx) {{
  if (bitmapCache.has(idx)) return bitmapCache.get(idx);
  if (inflightBitmaps.has(idx)) return inflightBitmaps.get(idx);

  const p = (async () => {{
    let blob = blobCache.get(idx);
    if (!blob) {{
      const resp = await fetch(`/api/frame/${{idx}}.png?b=${{manifest.batch_id || manifest.mode}}`);
      if (!resp.ok) throw new Error(`HTTP ${{resp.status}}`);
      blob = await resp.blob();
      if (manifest.total_frames <= MAX_BLOB_CACHE) {{
        blobCache.set(idx, blob);
      }}
    }}
    const bmp = await createImageBitmap(blob);
    bitmapCache.set(idx, bmp);
    return bmp;
  }})().finally(() => {{
    inflightBitmaps.delete(idx);
  }});

  inflightBitmaps.set(idx, p);
  return p;
}}

function pruneBitmaps(centerIdx) {{
  if (!manifest || !manifest.total_frames) return;
  const total = manifest.total_frames;
  const keep = new Set();
  for (let offset = 0; offset <= PREFETCH_AHEAD; offset++) {{
    keep.add((centerIdx + offset) % total);
  }}
  for (const [k, bmp] of bitmapCache.entries()) {{
    if (!keep.has(k)) {{
      try {{ bmp.close(); }} catch (_) {{}}
      bitmapCache.delete(k);
    }}
  }}
}}

function prefetchWindow(startIdx) {{
  if (!manifest || !manifest.total_frames) return;
  const total = manifest.total_frames;
  const count = Math.min(PREFETCH_AHEAD, total);
  for (let offset = 0; offset < count; offset++) {{
    const idx = (startIdx + offset) % total;
    if (!bitmapCache.has(idx) && !inflightBitmaps.has(idx)) {{
      loadBitmap(idx).catch(() => {{}});
    }}
  }}
  pruneBitmaps(startIdx);
}}

function updateHud() {{
  if (!manifest || !manifest.total_frames) return;
  const total = manifest.total_frames;
  const frameInfo = manifest.frames[currentIndex];
  fileLabel.textContent = frameInfo.encoded_path;
  fileLabel.title = frameInfo.encoded_path;
  if (frameInfo.is_repair) {{
    frameCounter.textContent = `REPAIR · ${{currentIndex + 1}}/${{total}}`;
    frameCounter.title = `Inter-frame RS repair frame | Beam ${{currentIndex + 1}}/${{total}}`;
  }} else {{
    frameCounter.textContent =
      `${{frameInfo.frame_index + 1}}/${{frameInfo.total_file_frames}} · ${{currentIndex + 1}}/${{total}}`;
    frameCounter.title =
      `File frame ${{frameInfo.frame_index + 1}}/${{frameInfo.total_file_frames}} | Set ${{currentIndex + 1}}/${{total}} | ${{manifest.source_file_count}} file(s)`;
  }}
  progressFill.style.width = `${{((currentIndex + 1) / total) * 100}}%`;
  playBtn.textContent = playing ? "Pause" : "Play";
  const cacheSuffix = (!cacheReady && cacheTotal > 0) ? ` · CACHE ${{cacheRendered}}/${{cacheTotal}}` : "";
  statusBadge.textContent = (playing ? `BEAM ${{(1000 / intervalMs).toFixed(1)}}fps` : "PAUSED") + cacheSuffix;
  statusBadge.className = "badge " + (playing ? "badge-ok" : "badge-warn");
  loopCheck.checked = loopEnabled;
  if (frameInfo.file_index >= 0) {{
    fileSelect.value = String(frameInfo.file_index);
  }}
}}

function blitBitmap(bmp) {{
  if (canvasEl.width !== bmp.width || canvasEl.height !== bmp.height) {{
    canvasEl.width = bmp.width;
    canvasEl.height = bmp.height;
  }}
  ctx.drawImage(bmp, 0, 0);
}}

async function showFrame(idx) {{
  if (!manifest || !manifest.total_frames) return;
  currentIndex = ((idx % manifest.total_frames) + manifest.total_frames) % manifest.total_frames;
  const cached = bitmapCache.get(currentIndex);
  if (cached) {{
    blitBitmap(cached);
    updateHud();
    prefetchWindow(currentIndex);
    return;
  }}
  updateHud();
  try {{
    const bmp = await loadBitmap(currentIndex);
    blitBitmap(bmp);
    prefetchWindow(currentIndex);
  }} catch (_) {{}}
}}

function stopRafLoop() {{
  if (rafId !== null) {{
    cancelAnimationFrame(rafId);
    rafId = null;
  }}
}}

function startRafLoop() {{
  stopRafLoop();
  if (!playing || !manifest || !manifest.total_frames) return;
  lastSwapTs = performance.now();

  const tick = (now) => {{
    if (!playing) {{
      rafId = null;
      return;
    }}
    if (now - lastSwapTs >= intervalMs) {{
      const total = manifest.total_frames;
      let nextIdx = currentIndex + 1;
      if (nextIdx >= total) {{
        if (loopEnabled) {{
          nextIdx = 0;
        }} else {{
          playing = false;
          updateHud();
          rafId = null;
          return;
        }}
      }}
      const nextBmp = bitmapCache.get(nextIdx);
      if (nextBmp) {{
        currentIndex = nextIdx;
        blitBitmap(nextBmp);
        lastSwapTs = now;
        updateHud();
        prefetchWindow(currentIndex);
      }} else {{
        // Trigger load and swap on next vsync once decoded
        loadBitmap(nextIdx).catch(() => {{}});
      }}
    }}
    rafId = requestAnimationFrame(tick);
  }};
  rafId = requestAnimationFrame(tick);
}}

function setPlaying(nextPlaying) {{
  playing = !!nextPlaying;
  updateHud();
  if (window.pywebview && window.pywebview.api && window.pywebview.api.set_keep_awake) {{
    try {{ window.pywebview.api.set_keep_awake(playing); }} catch (_) {{}}
  }}
  if (playing) {{
    prefetchWindow(currentIndex);
    startRafLoop();
    showHudTemporarily();
  }} else {{
    stopRafLoop();
  }}
}}

function stepLocal(delta) {{
  if (!manifest || !manifest.total_frames) return;
  const total = manifest.total_frames;
  let target = currentIndex + delta;
  if (target >= total) target = loopEnabled ? 0 : total - 1;
  if (target < 0) target = loopEnabled ? total - 1 : 0;
  lastSwapTs = performance.now();
  showFrame(target);
}}

async function pollRenderStatusInBackground() {{
  while (!cacheReady) {{
    try {{
      const resp = await fetch("/api/render-status");
      if (!resp.ok) break;
      const rs = await resp.json();
      cacheRendered = rs.rendered || 0;
      cacheTotal = rs.total || (manifest ? manifest.total_frames : 0);
      cacheReady = !!(rs.ready || rs.error);
      updateHud();
      if (cacheReady) break;
    }} catch (_) {{
      break;
    }}
    await new Promise(r => setTimeout(r, 350));
  }}
}}

async function init() {{
  const [mResp, sResp] = await Promise.all([
    fetch("/api/manifest"),
    fetch("/api/state"),
  ]);
  manifest = await mResp.json();
  const initialState = await sResp.json();

  canvasEl.width = manifest.width || 1920;
  canvasEl.height = manifest.height || 1080;

  fileSelect.innerHTML = "";
  for (const f of manifest.files) {{
    const opt = document.createElement("option");
    opt.value = String(f.file_index);
    opt.textContent = `${{f.encoded_path}} (${{f.frame_count}}f)`;
    fileSelect.appendChild(opt);
  }}

  currentIndex = initialState.current_index || 0;
  loopEnabled = !!initialState.loop;
  setIntervalOption(initialState.interval_ms || 200);
  lastServerRevision = initialState.revision || 0;

  const rs = manifest.render_status;
  cacheTotal = (rs && rs.total) ? rs.total : manifest.total_frames;
  cacheRendered = (rs && typeof rs.rendered === "number") ? rs.rendered : cacheTotal;
  cacheReady = !rs || !!rs.ready;

  // Stream Pass 1 immediately as frames render; Pass 2+ replays from the temp cache
  await showFrame(currentIndex);
  prefetchWindow(currentIndex);
  if (initialState.playing) {{
    setPlaying(true);
  }} else {{
    updateHud();
  }}
  if (!cacheReady) {{
    pollRenderStatusInBackground();
  }}

  // Listen for Server-Sent Events when an external synced Capture Client takes control
  const es = new EventSource("/api/events");
  es.onmessage = (ev) => {{
    try {{
      const s = JSON.parse(ev.data);
      if (s.revision <= lastServerRevision) return;
      lastServerRevision = s.revision;
      loopEnabled = !!s.loop;
      setIntervalOption(s.interval_ms);
      showFrame(s.current_index);
      setPlaying(s.playing);
    }} catch (_) {{}}
  }};
}}

playBtn.onclick = () => setPlaying(!playing);
prevBtn.onclick = () => stepLocal(-1);
nextBtn.onclick = () => stepLocal(1);
intervalSelect.onchange = () => {{
  setIntervalOption(Number(intervalSelect.value));
  updateHud();
}};
loopCheck.onchange = () => {{
  loopEnabled = loopCheck.checked;
}};
fileSelect.onchange = () => {{
  const fi = Number(fileSelect.value);
  const f = manifest.files[fi];
  if (f) {{
    lastSwapTs = performance.now();
    showFrame(f.start_frame);
  }}
}};
fsBtn.onclick = () => {{
  if (window.pywebview && window.pywebview.api && window.pywebview.api.toggle_fullscreen) {{
    window.pywebview.api.toggle_fullscreen();
    return;
  }}
  if (!document.fullscreenElement) {{
    document.documentElement.requestFullscreen().catch(() => {{}});
  }} else {{
    document.exitFullscreen().catch(() => {{}});
  }}
}};

document.addEventListener("mousemove", showHudTemporarily);
document.addEventListener("touchstart", showHudTemporarily);
document.addEventListener("fullscreenchange", () => {{
  if (document.fullscreenElement) hudEl.classList.add("hidden");
  else showHudTemporarily();
}});
document.addEventListener("keydown", (e) => {{
  showHudTemporarily();
  if (e.key === "ArrowRight" || e.key === "PageDown") {{ e.preventDefault(); stepLocal(1); }}
  else if (e.key === "ArrowLeft" || e.key === "PageUp") {{ e.preventDefault(); stepLocal(-1); }}
  else if (e.key === " ") {{ e.preventDefault(); setPlaying(!playing); }}
  else if (e.key === "f" || e.key === "F") {{ fsBtn.click(); }}
}});

init();
showHudTemporarily();
</script>
</body>
</html>
"""


def render_capture_html(default_sender_origin: str = "") -> str:
    """Mobile & desktop Camera Capture Client (installable PWA with WASM live decoding)."""
    pwa_head = (
        '<link rel="manifest" href="/manifest.webmanifest" />\n'
        '<link rel="icon" type="image/svg+xml" href="/icon.svg" />\n'
        '<meta name="theme-color" content="#0b1120" />\n'
        '<meta name="mobile-web-app-capable" content="yes" />\n'
        '<meta name="apple-mobile-web-app-capable" content="yes" />\n'
    )
    decoder_core_tag = '<script src="/wasm/decoder_core.js"></script>'
    wasm_enabled_js = "true"
    sw_script = (
        'if ("serviceWorker" in navigator) {\n'
        '  navigator.serviceWorker.register("/sw.js").catch(() => {});\n'
        '}\n'
    )
    nav_links = (
        '<a href="/">Sender / Home</a>\n'
        '      <a href="/capture" class="active">Camera Capture</a>\n'
        '      <a href="/unpack">Unzip Images</a>'
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1" />
{pwa_head}<title>light-beam — Camera Capture Client</title>
<style>
{BASE_CSS}
.video-wrap {{
  position: relative; width: 100%; background: #000; border-radius: 12px;
  overflow: hidden; border: 2px solid var(--border); aspect-ratio: 16 / 10;
  transition: border-color 0.15s;
}}
.video-wrap.flash {{ border-color: var(--accent-2); box-shadow: 0 0 0 3px rgba(34,197,94,0.4); }}
#camera {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
.overlay-pill {{
  position: absolute; top: 10px; left: 10px; background: rgba(15,23,42,0.82);
  padding: 5px 10px; border-radius: 8px; font-size: 12px; font-family: ui-monospace, monospace;
}}
.meter-bar {{ height: 6px; background: #1e293b; border-radius: 99px; overflow: hidden; margin-top: 6px; }}
.meter-fill {{ height: 100%; width: 0%; background: var(--accent); transition: width 0.08s; }}
.thumbs {{
  display: grid; grid-template-columns: repeat(auto-fill, minmax(110px, 1fr));
  gap: 8px; margin-top: 12px; max-height: 240px; overflow-y: auto;
}}
.thumb {{ border-radius: 6px; overflow: hidden; border: 1px solid var(--border); position: relative; background: #000; }}
.thumb img {{ width: 100%; aspect-ratio: 16/10; object-fit: cover; display: block; }}
.thumb span {{
  position: absolute; bottom: 2px; right: 4px; font-size: 11px;
  background: rgba(0,0,0,0.72); padding: 1px 5px; border-radius: 4px;
}}
.field {{ display: flex; flex-direction: column; gap: 4px; flex: 1; min-width: 180px; }}
.field label {{ font-size: 12px; color: var(--muted); }}
</style>
</head>
<body>
  <nav class="nav">
    <div class="brand"><span class="brand-dot"></span>LIGHT-BEAM CAPTURE</div>
    <div class="nav-links">
      {nav_links}
    </div>
  </nav>

  <main class="container">
    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:10px;">
        <div>
          <strong>Live Camera Viewfinder</strong>
          <div class="muted" id="cam-status">Click "Start Camera" and frame the full 1080p screen clearly.</div>
        </div>
        <div class="row">
          <button class="btn btn-primary" id="start-cam-btn">Start Camera</button>
          <button class="btn" id="snap-btn" disabled>Manual Snap</button>
        </div>
      </div>

      <div class="video-wrap" id="video-wrap">
        <video id="camera" autoplay playsinline muted></video>
        <div class="overlay-pill" id="live-pill">IDLE &middot; 0 snapshots</div>
      </div>

      <div style="margin-top:10px;">
        <div class="row" style="justify-content:space-between;">
          <span class="muted">Screen Change / Stability Meter</span>
          <span class="muted" id="meter-text">motion: 0.0 | diff: 0.0</span>
        </div>
        <div class="meter-bar"><div class="meter-fill" id="meter-fill"></div></div>
      </div>
    </div>

    <div class="card">
      <h3 style="margin-bottom:10px;">Automated Capture Mode</h3>
      <div class="row" style="margin-bottom:12px;">
        <div class="field">
          <label for="mode-select">Mode</label>
          <select id="mode-select">
            <option value="airgap">Air-Gap Auto-Watch (zero network to sender)</option>
            <option value="synced">Synced Auto-Beam (coordinates with Sender Server)</option>
          </select>
        </div>
        <div class="field">
          <label for="source-select">Capture Engine</label>
          <select id="source-select">
            <option value="stream" selected>Video Stream (High Throughput, zero shutter lag)</option>
            <option value="still">Still Photo (Max resolution, slower shutter)</option>
          </select>
        </div>
        <div class="field">
          <label for="live-decode-select">On-Device Live Decode</label>
          <select id="live-decode-select">
            <option value="wasm" selected>WASM Live Decode (auto-stop + RS repair + SHA-256)</option>
            <option value="off">Capture Only (unpack later on Machine B)</option>
          </select>
        </div>
        <div class="field" id="sender-url-wrap" style="display:none;">
          <label for="sender-url">Sender Server URL</label>
          <input id="sender-url" type="url" value="{default_sender_origin}" placeholder="http://192.168.1.10:8765" />
        </div>
        <div class="field" style="max-width:150px;">
          <label for="settle-ms">Settle Delay (ms)</label>
          <input id="settle-ms" type="number" value="80" min="30" max="5000" step="10" />
        </div>
        <div class="field" style="max-width:160px;">
          <label for="change-thresh">Change Sensitivity</label>
          <input id="change-thresh" type="number" value="6" min="2" max="40" step="1" />
        </div>
      </div>
      <div class="row">
        <button class="btn btn-success" id="auto-start-btn" disabled>Start Automated Capture</button>
        <button class="btn btn-danger" id="auto-stop-btn" disabled>Stop</button>
        <span class="muted" id="auto-status">Ready</span>
      </div>
      <div id="live-decode-panel" style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);">
        <div class="row" style="justify-content:space-between;">
          <strong style="font-size:13px;">Live WASM Decoder <span id="wasm-engine-badge" class="badge badge-warn">INIT</span></strong>
          <span class="muted mono" id="live-set-text">Waiting for first light-beam QR frame...</span>
        </div>
        <div class="meter-bar" style="margin-top:6px;"><div class="meter-fill" id="live-set-fill" style="background:var(--accent-2);"></div></div>
        <div class="row" style="margin-top:10px;" id="live-restore-row">
          <button class="btn btn-success" id="download-live-restored-btn" style="display:none;">Download Verified Restored Files (.zip)</button>
          <span class="muted mono" id="live-missing-text"></span>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;">
        <div>
          <strong>Captured Snapshots (<span id="snap-count">0</span>)</strong>
          <div class="muted">Download as a ZIP to move to another machine, or unzip right here.</div>
        </div>
        <div class="row">
          <button class="btn btn-primary" id="zip-btn" disabled>Download Snapshots (.zip)</button>
          <button class="btn btn-success" id="upload-unpack-btn" disabled>Unzip Now</button>
          <button class="btn" id="clear-btn" disabled>Clear</button>
        </div>
      </div>
      <div class="thumbs" id="thumbs"></div>
      <div id="unpack-inline" class="muted" style="margin-top:10px;"></div>
    </div>
  </main>

{decoder_core_tag}
<script>
// --- Minimal pure-JS Store-mode ZIP builder (zero CDN dependencies) ---
const CRC_TABLE = (() => {{
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {{
    let c = n;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
    t[n] = c >>> 0;
  }}
  return t;
}})();

function crc32(bytes) {{
  let c = 0xFFFFFFFF;
  for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
  return (c ^ 0xFFFFFFFF) >>> 0;
}}

function buildZipBlob(entries) {{
  const encoder = new TextEncoder();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {{
    const nameBytes = encoder.encode(entry.name);
    const data = entry.data;
    const crc = crc32(data);

    const lh = new ArrayBuffer(30 + nameBytes.length);
    const lv = new DataView(lh);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0, true);
    lv.setUint16(8, 0, true); // store
    lv.setUint16(10, 0, true);
    lv.setUint16(12, 0, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, data.length, true);
    lv.setUint32(22, data.length, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    new Uint8Array(lh, 30).set(nameBytes);
    localParts.push(new Uint8Array(lh), data);

    const ch = new ArrayBuffer(46 + nameBytes.length);
    const cv = new DataView(ch);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0, true);
    cv.setUint16(10, 0, true);
    cv.setUint16(12, 0, true);
    cv.setUint16(14, 0, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, data.length, true);
    cv.setUint32(24, data.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, 0, true);
    cv.setUint32(42, offset, true);
    new Uint8Array(ch, 46).set(nameBytes);
    centralParts.push(new Uint8Array(ch));

    offset += 30 + nameBytes.length + data.length;
  }}

  const centralSize = centralParts.reduce((s, p) => s + p.length, 0);
  const eocd = new ArrayBuffer(22);
  const ev = new DataView(eocd);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  return new Blob([...localParts, ...centralParts, new Uint8Array(eocd)], {{ type: "application/zip" }});
}}

// --- Camera & Stability Auto-Snapshot Engine ---
const videoEl = document.getElementById("camera");
const videoWrap = document.getElementById("video-wrap");
const camStatus = document.getElementById("cam-status");
const livePill = document.getElementById("live-pill");
const meterFill = document.getElementById("meter-fill");
const meterText = document.getElementById("meter-text");
const startCamBtn = document.getElementById("start-cam-btn");
const snapBtn = document.getElementById("snap-btn");
const modeSelect = document.getElementById("mode-select");
const sourceSelect = document.getElementById("source-select");
const liveDecodeSelect = document.getElementById("live-decode-select");
const wasmEngineBadge = document.getElementById("wasm-engine-badge");
const liveSetText = document.getElementById("live-set-text");
const liveSetFill = document.getElementById("live-set-fill");
const liveMissingText = document.getElementById("live-missing-text");
const downloadLiveRestoredBtn = document.getElementById("download-live-restored-btn");
const senderUrlWrap = document.getElementById("sender-url-wrap");
const senderUrlInput = document.getElementById("sender-url");
const settleMsInput = document.getElementById("settle-ms");
const changeThreshInput = document.getElementById("change-thresh");
const autoStartBtn = document.getElementById("auto-start-btn");
const autoStopBtn = document.getElementById("auto-stop-btn");
const autoStatus = document.getElementById("auto-status");
const snapCountEl = document.getElementById("snap-count");
const thumbsEl = document.getElementById("thumbs");
const zipBtn = document.getElementById("zip-btn");
const uploadUnpackBtn = document.getElementById("upload-unpack-btn");
const clearBtn = document.getElementById("clear-btn");
const unpackInline = document.getElementById("unpack-inline");

let stream = null;
let imageCapture = null;
let snapshots = []; // {{ name, bytes: Uint8Array, url }}
let autoRunning = false;
let stopRequested = false;

// --- Offline Browser WASM Live Decoder (ZXing-C++ Web Worker + BarcodeDetector fallback) ---
const WASM_WORKER_AVAILABLE = {wasm_enabled_js};
const liveSession = (typeof LightBeamCore !== "undefined") ? new LightBeamCore.LightBeamLiveSession() : null;
let wasmWorker = null;
let wasmWorkerReady = false;
let wasmInitDone = false;
let nativeBarcodeDetector = null;
let decodeBusy = false;
let decodeReqId = 0;
const pendingScans = new Map(); // reqId -> resolve({{ texts, ms, engine }})
let liveAssembledFiles = null;

function initLiveDecoderEngine() {{
  if (!liveSession) {{
    wasmInitDone = true;
    wasmEngineBadge.textContent = "UNAVAILABLE";
    wasmEngineBadge.className = "badge badge-err";
    return;
  }}
  if (typeof BarcodeDetector !== "undefined") {{
    try {{
      nativeBarcodeDetector = new BarcodeDetector({{ formats: ["qr_code"] }});
    }} catch (_) {{
      nativeBarcodeDetector = null;
    }}
  }}
  if (WASM_WORKER_AVAILABLE && typeof Worker !== "undefined") {{
    try {{
      wasmWorker = new Worker("/wasm/wasm_worker.js");
      wasmWorker.onmessage = (ev) => {{
        const msg = ev.data;
        if (!msg) return;
        if (msg.type === "ready") {{
          wasmWorkerReady = true;
          wasmInitDone = true;
          wasmEngineBadge.textContent = "ZXING-WASM";
          wasmEngineBadge.className = "badge badge-ok";
        }} else if (msg.type === "error") {{
          wasmWorkerReady = false;
          wasmInitDone = true;
          wasmEngineBadge.textContent = nativeBarcodeDetector ? "NATIVE QR" : "OFFLINE";
          wasmEngineBadge.className = "badge " + (nativeBarcodeDetector ? "badge-ok" : "badge-warn");
        }} else if (msg.type === "result") {{
          decodeBusy = false;
          const resolver = pendingScans.get(msg.id);
          if (resolver) {{
            pendingScans.delete(msg.id);
            resolver({{ texts: msg.texts || [], ms: msg.ms || 0, engine: "wasm" }});
          }} else {{
            handleLiveQrTexts(msg.texts || [], msg.ms || 0, "wasm");
          }}
        }}
      }};
      wasmWorker.postMessage({{ type: "init", wasmUrl: "/wasm/zxing_reader.wasm" }});
    }} catch (_) {{
      wasmWorker = null;
      wasmInitDone = true;
    }}
  }} else {{
    wasmInitDone = true;
  }}
  if (!wasmWorker) {{
    wasmEngineBadge.textContent = nativeBarcodeDetector ? "NATIVE QR" : "NO WASM";
    wasmEngineBadge.className = "badge " + (nativeBarcodeDetector ? "badge-ok" : "badge-warn");
  }}
}}

async function handleLiveQrTexts(texts, decodeMs, engineName) {{
  if (!liveSession) {{
    return {{ validTiles: 0, newTiles: 0, newlyRecovered: [], summary: null }};
  }}
  if (!texts.length) {{
    return {{ validTiles: 0, newTiles: 0, newlyRecovered: [], summary: liveSession.getSummary() }};
  }}
  const res = liveSession.ingestQrTexts(texts);
  const sum = res.summary;
  if (sum.totalSource > 0) {{
    const pct = Math.min(100, Math.round((sum.capturedSource / sum.totalSource) * 100));
    liveSetFill.style.width = `${{pct}}%`;
    const repNote = sum.repairFramesReceived > 0
      ? ` (+${{sum.repairFramesReceived}} repair, ${{sum.recoveredViaRepair}} repaired)`
      : "";
    liveSetText.textContent =
      `${{sum.capturedSource}} / ${{sum.totalSource}} set frame(s)${{repNote}} · ${{decodeMs}}ms (${{engineName}})`;
    const firstMissing = sum.batches.flatMap(b => b.missingFrames).slice(0, 12);
    liveMissingText.textContent = sum.isComplete
      ? "ALL FRAMES VERIFIED!"
      : (firstMissing.length ? `Missing: #${{firstMissing.join(", #")}}${{sum.totalSource - sum.capturedSource > 12 ? " ..." : ""}}` : "");
  }} else if (res.newTiles > 0) {{
    liveSetText.textContent = `Accumulating partial QR tiles (${{sum.tilesAccepted}} valid CRC-32 tiles)...`;
  }}

  if (sum.isComplete && !liveAssembledFiles) {{
    stopRequested = true;
    autoStatus.textContent = "Set complete! Verifying SHA-256 checksums on device...";
    try {{
      const assembled = await liveSession.assembleFiles();
      liveAssembledFiles = assembled;
      downloadLiveRestoredBtn.style.display = "inline-flex";
      downloadLiveRestoredBtn.textContent = `Download Verified Restored Files (${{assembled.length}} file(s), .zip)`;
      autoStatus.textContent = `Verified ${{assembled.length}} file(s) with SHA-256 on device!`;
      livePill.textContent = `COMPLETE · ${{assembled.length}} verified file(s)`;
    }} catch (err) {{
      autoStatus.textContent = `On-device assembly error: ${{err.message}} (use Snapshot ZIP fallback)`;
    }}
  }}
  return res;
}}

function hasLiveQrEngine() {{
  return !!(liveSession && ((wasmWorker && wasmWorkerReady) || nativeBarcodeDetector));
}}

async function scanCanvasForLightBeam(canvas) {{
  if (!liveSession) return null;
  if (wasmWorker && wasmWorkerReady) {{
    decodeBusy = true;
    const w = canvas.width;
    const h = canvas.height;
    const imgData = captureCtx.getImageData(0, 0, w, h);
    const id = ++decodeReqId;
    const raw = await new Promise((resolve) => {{
      pendingScans.set(id, resolve);
      wasmWorker.postMessage(
        {{ type: "scan", id, width: w, height: h, buffer: imgData.data.buffer }},
        [imgData.data.buffer]
      );
    }});
    const ingested = await handleLiveQrTexts(raw.texts, raw.ms, raw.engine);
    return {{ ...ingested, engine: raw.engine, decodeMs: raw.ms }};
  }}
  if (nativeBarcodeDetector) {{
    decodeBusy = true;
    const t0 = performance.now();
    try {{
      const codes = await nativeBarcodeDetector.detect(canvas);
      const ms = Math.round(performance.now() - t0);
      const texts = codes.map(c => c.rawValue).filter(Boolean);
      const ingested = await handleLiveQrTexts(texts, ms, "native");
      return {{ ...ingested, engine: "native", decodeMs: ms }};
    }} catch (_) {{
      return {{ validTiles: 0, newTiles: 0, newlyRecovered: [], summary: liveSession.getSummary(), engine: "native", decodeMs: 0 }};
    }} finally {{
      decodeBusy = false;
    }}
  }}
  return null;
}}

function dispatchLiveFrameDecode(canvas) {{
  if (liveDecodeSelect.value !== "wasm" || !liveSession || decodeBusy || liveAssembledFiles) return;
  scanCanvasForLightBeam(canvas).catch(() => {{}});
}}

downloadLiveRestoredBtn.onclick = () => {{
  if (!liveAssembledFiles || !liveAssembledFiles.length) return;
  const zipEntries = liveAssembledFiles.map(f => ({{ name: f.path, data: f.data }}));
  const blob = buildZipBlob(zipEntries);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "light-beam-restored-verified.zip";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}};

initLiveDecoderEngine();

const analysisCanvas = document.createElement("canvas");
analysisCanvas.width = 160;
analysisCanvas.height = 90;
const analysisCtx = analysisCanvas.getContext("2d", {{ willReadFrequently: true }});

const captureCanvas = document.createElement("canvas");
const captureCtx = captureCanvas.getContext("2d");

let prevGray = null;
let lastCapturedGray = null;
let stableRun = 0;

function sampleGray() {{
  analysisCtx.drawImage(videoEl, 0, 0, 160, 90);
  const img = analysisCtx.getImageData(0, 0, 160, 90).data;
  const g = new Uint8Array(160 * 90);
  for (let i = 0, j = 0; i < img.length; i += 4, j++) {{
    g[j] = (img[i] * 77 + img[i + 1] * 150 + img[i + 2] * 29) >> 8;
  }}
  return g;
}}

function meanAbsDiff(a, b) {{
  let sum = 0;
  for (let i = 0; i < a.length; i++) sum += Math.abs(a[i] - b[i]);
  return sum / a.length;
}}

// Fast visual pre-filter for Snapshot-Only (No WASM) mode: rejects low-contrast walls/carpets
// by requiring strong bimodal luminance contrast and sharp high-contrast QR edge transitions.
function hasQrVisualSignature(gray) {{
  const hist = new Uint16Array(256);
  let strongEdges = 0;
  const W = 160, H = 90;
  for (let y = 0; y < H; y++) {{
    const row = y * W;
    for (let x = 0; x < W; x++) {{
      const v = gray[row + x];
      hist[v]++;
      if (x > 0 && Math.abs(v - gray[row + x - 1]) >= 40) strongEdges++;
      if (y > 0 && Math.abs(v - gray[row - W + x]) >= 40) strongEdges++;
    }}
  }}
  const total = W * H;
  let acc = 0, p05 = 0, p95 = 255;
  for (let i = 0; i < 256; i++) {{
    acc += hist[i];
    if (acc >= total * 0.05) {{ p05 = i; break; }}
  }}
  acc = 0;
  for (let i = 255; i >= 0; i--) {{
    acc += hist[i];
    if (acc >= total * 0.05) {{ p95 = i; break; }}
  }}
  const contrast = p95 - p05;
  const edgeRatio = strongEdges / (2 * total);
  return contrast >= 70 && edgeRatio >= 0.035;
}}

function updateButtons() {{
  const hasCam = !!stream;
  snapBtn.disabled = !hasCam;
  autoStartBtn.disabled = !hasCam || autoRunning;
  autoStopBtn.disabled = !autoRunning;
  const hasSnaps = snapshots.length > 0;
  zipBtn.disabled = !hasSnaps;
  uploadUnpackBtn.disabled = !hasSnaps;
  clearBtn.disabled = !hasSnaps;
  snapCountEl.textContent = String(snapshots.length);
  livePill.textContent = `${{autoRunning ? "AUTO" : (hasCam ? "LIVE" : "IDLE")}} · ${{snapshots.length}} snapshot(s)`;
}}

async function commitSnapshotBlob(blob, customName) {{
  const buf = new Uint8Array(await blob.arrayBuffer());
  const idx = snapshots.length + 1;
  const name = customName || `snap_${{String(idx).padStart(4, "0")}}.jpg`;
  const url = URL.createObjectURL(blob);
  snapshots.push({{ name, data: buf, url }});
  lastCapturedGray = sampleGray();

  // Visual flash feedback
  videoWrap.classList.add("flash");
  setTimeout(() => videoWrap.classList.remove("flash"), 140);

  if (snapshots.length <= 200) {{
    const div = document.createElement("div");
    div.className = "thumb";
    div.innerHTML = `<img src="${{url}}" alt="${{name}}" /><span>#${{idx}}</span>`;
    thumbsEl.prepend(div);
  }}
  updateButtons();
  return name;
}}

async function takeSnapshot(customName, {{ requireValidQr = false }} = {{}}) {{
  if (!stream) return null;
  let blob = null;
  const useStill = sourceSelect.value === "still" && imageCapture && !requireValidQr;
  if (useStill) {{
    try {{
      blob = await imageCapture.takePhoto();
    }} catch (_) {{
      blob = null;
    }}
  }}
  captureCanvas.width = videoEl.videoWidth || 1920;
  captureCanvas.height = videoEl.videoHeight || 1080;
  captureCtx.drawImage(videoEl, 0, 0, captureCanvas.width, captureCanvas.height);

  if (requireValidQr) {{
    const scanRes = await scanCanvasForLightBeam(captureCanvas);
    if (scanRes) {{
      if (scanRes.validTiles === 0) {{
        return {{ status: "no-qr", scanRes }};
      }}
      if (scanRes.newTiles === 0 && scanRes.newlyRecovered.length === 0) {{
        lastCapturedGray = sampleGray();
        return {{ status: "duplicate", scanRes }};
      }}
      blob = await new Promise(res => captureCanvas.toBlob(res, "image/jpeg", 0.90));
      const savedName = await commitSnapshotBlob(blob, customName);
      return {{ status: "captured", name: savedName, scanRes }};
    }}
  }} else {{
    dispatchLiveFrameDecode(captureCanvas);
  }}

  if (!blob) {{
    blob = await new Promise(res => captureCanvas.toBlob(res, "image/jpeg", 0.90));
  }}
  const savedName = await commitSnapshotBlob(blob, customName);
  return {{ status: "captured", name: savedName, scanRes: null }};
}}

function sleep(ms) {{ return new Promise(r => setTimeout(r, ms)); }}
function nextFrame() {{ return new Promise(r => requestAnimationFrame(() => r())); }}

async function runAirGapLoop() {{
  autoRunning = true;
  stopRequested = false;
  prevGray = null;
  lastCapturedGray = null;
  stableRun = 0;
  let stableSince = performance.now();
  let lastVideoTime = -1;
  let lastRejectTs = 0;
  updateButtons();

  // Wait briefly for WASM worker initialization so we never falsely capture before QR gating is active
  if (liveDecodeSelect.value === "wasm" && !wasmInitDone && !hasLiveQrEngine()) {{
    autoStatus.textContent = "Initializing offline WASM QR verifier...";
    const waitUntil = performance.now() + 4000;
    while (!stopRequested && !wasmInitDone && !hasLiveQrEngine() && performance.now() < waitUntil) {{
      await sleep(50);
    }}
  }}

  const qrGated = liveDecodeSelect.value === "wasm" && hasLiveQrEngine();
  autoStatus.textContent = qrGated
    ? "Watching for verified light-beam QR frames (non-QR scenes ignored)..."
    : "Watching monitor for high-contrast settled slides...";

  while (!stopRequested) {{
    await nextFrame();
    if (stopRequested) break;
    // Skip redundant analysis if video element has not advanced to a new camera frame
    if (videoEl.currentTime === lastVideoTime) continue;
    lastVideoTime = videoEl.currentTime;

    const now = performance.now();
    const cur = sampleGray();
    const motion = prevGray ? meanAbsDiff(cur, prevGray) : 0;
    prevGray = cur;
    const diffCap = lastCapturedGray ? meanAbsDiff(cur, lastCapturedGray) : 255;

    if (motion <= 4.0) {{
      if (stableRun === 0) stableSince = now;
      stableRun++;
    }} else {{
      stableRun = 0;
    }}

    meterText.textContent = `motion: ${{motion.toFixed(1)}} | diff: ${{diffCap.toFixed(1)}} | stable: ${{stableRun}}`;
    meterFill.style.width = `${{Math.min(100, (diffCap / 30) * 100)}}%`;

    const thresh = Number(changeThreshInput.value) || 6;
    const settleMs = Math.max(30, Number(settleMsInput.value) || 80);
    const settledLongEnough = stableRun >= 2 && (now - stableSince) >= settleMs;
    const useQrGate = liveDecodeSelect.value === "wasm" && hasLiveQrEngine();

    if ((lastCapturedGray === null || diffCap >= thresh) && settledLongEnough) {{
      if (useQrGate) {{
        // Avoid hammering WASM on an unchanging wall/carpet; re-probe every 300ms
        if (now - lastRejectTs < 300 && motion <= 1.5) {{
          continue;
        }}
        const res = await takeSnapshot(null, {{ requireValidQr: true }});
        if (!res || res.status === "no-qr") {{
          lastRejectTs = performance.now();
          autoStatus.textContent = "No light-beam QR detected — point camera at the monitor.";
        }} else if (res.status === "duplicate") {{
          autoStatus.textContent = "Already captured this light-beam frame — waiting for next slide...";
        }} else if (!stopRequested) {{
          autoStatus.textContent = `Verified & captured frame #${{snapshots.length}} — watching...`;
        }}
        stableRun = 0;
      }} else {{
        if (!hasQrVisualSignature(cur)) {{
          autoStatus.textContent = "Scene lacks QR contrast (wall/blank surface ignored) — point at monitor.";
          stableRun = 0;
          continue;
        }}
        autoStatus.textContent = `Captured frame #${{snapshots.length + 1}} (video stream) — watching...`;
        await takeSnapshot();
        stableRun = 0;
      }}
    }}
  }}
  autoRunning = false;
  if (!liveAssembledFiles) {{
    autoStatus.textContent = `Stopped (${{snapshots.length}} snapshot(s) captured).`;
  }}
  updateButtons();
}}

async function runSyncedBeam() {{
  const baseUrl = (senderUrlInput.value || window.location.origin).replace(/\\/+$/, "");
  autoRunning = true;
  stopRequested = false;
  updateButtons();
  try {{
    autoStatus.textContent = `Connecting to ${{baseUrl}}...`;
    const mResp = await fetch(`${{baseUrl}}/api/manifest`);
    if (!mResp.ok) throw new Error(`HTTP ${{mResp.status}} fetching manifest`);
    const manifest = await mResp.json();
    const total = manifest.total_frames;

    // Pause autonomous playback so this capture client steps frames deterministically
    await fetch(`${{baseUrl}}/api/control`, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ action: "pause" }}),
    }});

    const settleMs = Math.max(150, Number(settleMsInput.value) || 450);
    for (let i = 0; i < total; i++) {{
      if (stopRequested) break;
      const fi = manifest.frames[i];
      autoStatus.textContent = `Beaming frame ${{i + 1}}/${{total}}: ${{fi.encoded_path}} (${{fi.frame_index + 1}}/${{fi.total_file_frames}})`;
      await fetch(`${{baseUrl}}/api/control`, {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ action: "jump", index: i }}),
      }});
      await sleep(settleMs);
      if (stopRequested) break;
      const pad = String(i + 1).padStart(4, "0");
      await takeSnapshot(`beam_${{pad}}_of_${{String(total).padStart(4, "0")}}.jpg`);
    }}
    autoStatus.textContent = stopRequested
      ? `Stopped early (${{snapshots.length}} snapshot(s)).`
      : `Complete! Captured all ${{total}} frame(s). Ready to Download ZIP or Unzip.`;
  }} catch (err) {{
    autoStatus.textContent = `Synced capture error: ${{err.message}}`;
  }} finally {{
    autoRunning = false;
    updateButtons();
  }}
}}

modeSelect.onchange = () => {{
  senderUrlWrap.style.display = modeSelect.value === "synced" ? "flex" : "none";
}};

startCamBtn.onclick = async () => {{
  try {{
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
      throw new Error("Camera API unavailable. Over LAN, start the server with --https.");
    }}
    stream = await navigator.mediaDevices.getUserMedia({{
      video: {{
        facingMode: {{ ideal: "environment" }},
        width: {{ ideal: 1920 }},
        height: {{ ideal: 1080 }},
        frameRate: {{ ideal: 60, min: 30 }},
      }},
      audio: false,
    }});
    videoEl.srcObject = stream;
    const track = stream.getVideoTracks()[0];
    const settings = track.getSettings ? track.getSettings() : {{}};
    if (typeof ImageCapture !== "undefined") {{
      try {{ imageCapture = new ImageCapture(track); }} catch (_) {{ imageCapture = null; }}
    }}
    camStatus.textContent = `Camera active (${{settings.width || "?"}}x${{settings.height || "?"}})`;
    startCamBtn.textContent = "Camera Running";
    startCamBtn.disabled = true;
    updateButtons();
  }} catch (err) {{
    camStatus.textContent = `Camera error: ${{err.message}}`;
  }}
}};

snapBtn.onclick = () => takeSnapshot();
autoStartBtn.onclick = () => {{
  if (modeSelect.value === "synced") runSyncedBeam();
  else runAirGapLoop();
}};
autoStopBtn.onclick = () => {{ stopRequested = true; }};

clearBtn.onclick = () => {{
  for (const s of snapshots) URL.revokeObjectURL(s.url);
  snapshots = [];
  thumbsEl.innerHTML = "";
  lastCapturedGray = null;
  unpackInline.textContent = "";
  if (liveSession) liveSession.reset();
  liveAssembledFiles = null;
  liveSetFill.style.width = "0%";
  liveSetText.textContent = "Waiting for first light-beam QR frame...";
  liveMissingText.textContent = "";
  downloadLiveRestoredBtn.style.display = "none";
  updateButtons();
}};

zipBtn.onclick = () => {{
  const blob = buildZipBlob(snapshots);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "light-beam-snapshots.zip";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}};

uploadUnpackBtn.onclick = async () => {{
  unpackInline.textContent = `Uploading ${{snapshots.length}} snapshot(s) to unpacker...`;
  uploadUnpackBtn.disabled = true;
  try {{
    const fd = new FormData();
    const zipBlob = buildZipBlob(snapshots);
    fd.append("files", zipBlob, "light-beam-snapshots.zip");
    const resp = await fetch("/api/unpack", {{ method: "POST", body: fd }});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || `HTTP ${{resp.status}}`);
    const batchNotes = (data.batches || []).map(b =>
      b.complete
        ? `Set ${{b.batch_id}}: ${{b.captured_frames.length}}/${{b.total_frames}} complete`
        : `Set ${{b.batch_id}}: ${{b.captured_frames.length}}/${{b.total_frames}} (missing #${{b.missing_frames.join(", #")}})`
    ).join(" · ");
    unpackInline.innerHTML =
      `Decoded <strong>${{data.restored_files.length}}</strong> file(s) from ${{data.scanned_count}} snapshot(s). ` +
      (batchNotes ? `<span class="mono">${{batchNotes}}</span> ` : "") +
      (data.download_zip_url ? `<a class="btn btn-success" style="margin-left:8px;" href="${{data.download_zip_url}}">Download Restored Files (.zip)</a>` : "");
  }} catch (err) {{
    unpackInline.textContent = `Unpack failed: ${{err.message}}`;
  }} finally {{
    updateButtons();
  }}
}};

document.addEventListener("keydown", (e) => {{
  if (e.key === " " && stream && !autoRunning && e.target.tagName !== "INPUT") {{
    e.preventDefault();
    takeSnapshot();
  }}
}});

updateButtons();
{sw_script}</script>
</body>
</html>
"""


def render_pwa_icon_svg() -> str:
    """Vector app icon for the installable light-beam PWA."""
    return """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" rx="112" fill="#0b1120"/>
  <rect x="64" y="64" width="120" height="120" rx="16" fill="#38bdf8"/>
  <rect x="92" y="92" width="64" height="64" rx="8" fill="#0b1120"/>
  <rect x="112" y="112" width="24" height="24" rx="4" fill="#38bdf8"/>
  <rect x="328" y="64" width="120" height="120" rx="16" fill="#38bdf8"/>
  <rect x="356" y="92" width="64" height="64" rx="8" fill="#0b1120"/>
  <rect x="376" y="112" width="24" height="24" rx="4" fill="#38bdf8"/>
  <rect x="64" y="328" width="120" height="120" rx="16" fill="#38bdf8"/>
  <rect x="92" y="356" width="64" height="64" rx="8" fill="#0b1120"/>
  <rect x="112" y="376" width="24" height="24" rx="4" fill="#38bdf8"/>
  <polygon points="256,160 368,368 296,368 256,288 216,368 144,368" fill="#22c55e"/>
</svg>
"""


def render_pwa_manifest_json() -> str:
    """Web App Manifest so Android Chrome can install /capture as a standalone app."""
    return """{
  "name": "light-beam Capture",
  "short_name": "light-beam",
  "description": "Optical air-gap camera capture client for light-beam",
  "start_url": "/capture",
  "display": "standalone",
  "background_color": "#0b1120",
  "theme_color": "#0b1120",
  "icons": [
    {
      "src": "/icon.svg",
      "sizes": "any",
      "type": "image/svg+xml",
      "purpose": "any maskable"
    }
  ]
}
"""


def render_pwa_sw_js() -> str:
    """Minimal offline-first Service Worker caching the /capture app shell and WASM reader."""
    return """const CACHE = "light-beam-pwa-v2";
const ASSETS = [
  "/capture",
  "/manifest.webmanifest",
  "/icon.svg",
  "/wasm/decoder_core.js",
  "/wasm/wasm_worker.js",
  "/wasm/zxing_reader.js",
  "/wasm/zxing_reader.wasm",
];
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});
self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET" || e.request.url.includes("/api/")) return;
  e.respondWith(
    caches.match(e.request).then((cached) => cached || fetch(e.request))
  );
});
"""


def render_unpack_html() -> str:
    """Web Unpacker UI: upload camera photos or snapshot ZIPs and download restored codebase."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>light-beam — Unzip Images Back to Files</title>
<style>
{BASE_CSS}
.dropzone {{
  border: 2px dashed #475569; border-radius: 12px; padding: 34px 20px;
  text-align: center; cursor: pointer; background: rgba(15, 23, 42, 0.55);
  transition: border-color 0.15s, background 0.15s;
}}
.dropzone.dragover {{ border-color: var(--accent); background: rgba(56, 189, 248, 0.08); }}
.dropzone h2 {{ font-size: 18px; margin-bottom: 6px; }}
table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 14px; }}
th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); }}
th {{ color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }}
.mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }}
</style>
</head>
<body>
  <nav class="nav">
    <div class="brand"><span class="brand-dot"></span>LIGHT-BEAM UNZIPPER</div>
    <div class="nav-links">
      <a href="/">Sender / Home</a>
      <a href="/capture">Camera Capture</a>
      <a href="/unpack" class="active">Unzip Images</a>
    </div>
  </nav>

  <main class="container">
    <div class="card">
      <div class="dropzone" id="dropzone">
        <h2>Drop camera photos, recorded video (<code>.mp4</code>/<code>.webm</code>), or <code>light-beam-snapshots.zip</code> here</h2>
        <p class="muted">Supports JPG, PNG, WebP photos, 30/60fps camera videos, and ZIP bundles. Drop additional clips or retry photos anytime to complete partial sets.</p>
        <input id="file-input" type="file" multiple accept="image/*,video/*,.zip" style="display:none;" />
        <div style="margin-top:14px;">
          <button class="btn btn-primary" type="button" id="pick-btn">Choose Photos / Video / ZIP</button>
          <button class="btn" type="button" id="reset-btn" style="display:none;">Start Fresh Session</button>
        </div>
      </div>
      <div id="status-line" class="muted" style="margin-top:12px;"></div>
    </div>

    <div class="card" id="results-card" style="display:none;">
      <div class="row" style="justify-content:space-between;margin-bottom:8px;">
        <div>
          <strong id="summary-title">Decoded Transfers</strong>
          <div class="muted" id="summary-sub"></div>
        </div>
        <a id="download-zip-btn" class="btn btn-success" href="#" style="display:none;">Download All Restored Files (.zip)</a>
      </div>
      <div id="batches-summary" style="margin-bottom:10px;display:none;"></div>
      <table>
        <thead>
          <tr>
            <th>File Path</th>
            <th>Size</th>
            <th>Frames</th>
            <th>SHA-256</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody id="transfers-body"></tbody>
      </table>

      <div id="restored-section" style="margin-top:20px;display:none;">
        <strong>Restored Files Ready to Download</strong>
        <table>
          <thead>
            <tr><th>Path</th><th>Size</th><th>Download</th></tr>
          </thead>
          <tbody id="restored-body"></tbody>
        </table>
      </div>
    </div>
  </main>

<script>
const dropzone = document.getElementById("dropzone");
const fileInput = document.getElementById("file-input");
const pickBtn = document.getElementById("pick-btn");
const resetBtn = document.getElementById("reset-btn");
const statusLine = document.getElementById("status-line");
const resultsCard = document.getElementById("results-card");
const summaryTitle = document.getElementById("summary-title");
const summarySub = document.getElementById("summary-sub");
const batchesSummary = document.getElementById("batches-summary");
const downloadZipBtn = document.getElementById("download-zip-btn");
const transfersBody = document.getElementById("transfers-body");
const restoredSection = document.getElementById("restored-section");
const restoredBody = document.getElementById("restored-body");

let currentJobId = null;

function esc(s) {{
  return String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]));
}}

async function uploadFiles(fileList) {{
  if (!fileList || !fileList.length) return;
  statusLine.textContent = `Decoding ${{fileList.length}} uploaded file(s) with multi-pass QR + perspective recovery...`;
  const fd = new FormData();
  for (const f of fileList) fd.append("files", f, f.name);
  const url = currentJobId ? `/api/unpack?job_id=${{encodeURIComponent(currentJobId)}}` : "/api/unpack";
  try {{
    const resp = await fetch(url, {{ method: "POST", body: fd }});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || `HTTP ${{resp.status}}`);
    currentJobId = data.job_id;
    resetBtn.style.display = "inline-flex";
    renderResults(data);
    statusLine.textContent = `Done! Scanned ${{data.scanned_count}} image(s) total in this session.`;
  }} catch (err) {{
    statusLine.textContent = `Error: ${{err.message}}`;
  }}
}}

function renderResults(data) {{
  resultsCard.style.display = "block";
  summaryTitle.textContent = `${{data.transfers.length}} Transfer(s) Detected`;
  summarySub.textContent = `${{data.scanned_count}} image(s) scanned · ${{data.restored_files.length}} file(s) restored`;

  const batches = data.batches || [];
  if (batches.length > 0) {{
    batchesSummary.style.display = "block";
    batchesSummary.innerHTML = batches.map(b => {{
      const repInfo = b.repair_frames_received > 0
        ? ` (+${{b.repair_frames_received}} repair, ${{b.recovered_via_repair}} repaired)`
        : "";
      const badge = b.complete
        ? '<span class="badge badge-ok">SET COMPLETE</span>'
        : `<span class="badge badge-warn">MISSING SET IMAGE(S): ${{esc(b.missing_frames.join(", "))}}</span>`;
      return `<div class="row" style="margin-bottom:4px;"><span class="mono">Set ${{esc(b.batch_id)}}: ${{b.captured_frames.length}} / ${{b.total_frames}} image(s)${{esc(repInfo)}}</span> ${{badge}}</div>`;
    }}).join("");
  }} else {{
    batchesSummary.style.display = "none";
    batchesSummary.innerHTML = "";
  }}

  if (data.download_zip_url && data.restored_files.length > 0) {{
    downloadZipBtn.href = data.download_zip_url;
    downloadZipBtn.style.display = "inline-flex";
  }} else {{
    downloadZipBtn.style.display = "none";
  }}

  transfersBody.innerHTML = "";
  for (const tr of data.transfers) {{
    const badge = tr.complete
      ? '<span class="badge badge-ok">VERIFIED</span>'
      : `<span class="badge badge-warn">MISSING ${{esc(tr.missing_frames.join(", "))}}</span>`;
    const row = document.createElement("tr");
    row.innerHTML = `
      <td class="mono">${{esc(tr.file_path || tr.file_name || ("Transfer " + tr.transfer_id))}}</td>
      <td class="mono">${{tr.file_size != null ? tr.file_size.toLocaleString() + " B" : "—"}}</td>
      <td class="mono">${{tr.decoded_frames.length}} / ${{tr.total_frames}}</td>
      <td class="mono">${{esc((tr.sha256 || "—").slice(0, 12))}}</td>
      <td>${{badge}}</td>
    `;
    transfersBody.appendChild(row);
  }}

  if (data.restored_files.length > 0) {{
    restoredSection.style.display = "block";
    restoredBody.innerHTML = "";
    for (const rf of data.restored_files) {{
      const row = document.createElement("tr");
      row.innerHTML = `
        <td class="mono">${{esc(rf.path)}}</td>
        <td class="mono">${{rf.size.toLocaleString()}} B</td>
        <td><a class="btn" href="${{rf.download_url}}">Download</a></td>
      `;
      restoredBody.appendChild(row);
    }}
  }} else {{
    restoredSection.style.display = "none";
  }}
}}

pickBtn.onclick = () => fileInput.click();
fileInput.onchange = () => {{ uploadFiles(fileInput.files); fileInput.value = ""; }};
resetBtn.onclick = () => {{
  currentJobId = null;
  resetBtn.style.display = "none";
  resultsCard.style.display = "none";
  statusLine.textContent = "Started a fresh unzip session.";
}};

dropzone.addEventListener("dragover", (e) => {{ e.preventDefault(); dropzone.classList.add("dragover"); }});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {{
  e.preventDefault();
  dropzone.classList.remove("dragover");
  uploadFiles(e.dataTransfer.files);
}});
</script>
</body>
</html>
"""
