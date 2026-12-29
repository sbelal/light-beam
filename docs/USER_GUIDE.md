# light-beam User Guide

This guide walks through every way to use `light-beam` — from encoding a single Python file to automatically beaming an entire codebase across an air gap and unzipping the captured images on another machine.

---

## Table of Contents

1. [Installation](#1-installation)
2. [Workflow 1: Single File Transfer](#2-workflow-1-single-file-transfer)
3. [Workflow 2: Automated Codebase Transfer (Air-Gap Mode)](#3-workflow-2-automated-codebase-transfer-air-gap-mode)
4. [Workflow 3: Automated Codebase Transfer (Server-Synced Mode)](#4-workflow-3-automated-codebase-transfer-server-synced-mode)
5. [Unzipping Captured Images on the Receiving Machine](#5-unzipping-captured-images-on-the-receiving-machine)
6. [Choosing a Density Profile](#6-choosing-a-density-profile)
7. [Best Practices for Photographing a Monitor](#7-best-practices-for-photographing-a-monitor)
8. [CLI Command Reference](#8-cli-command-reference)
9. [Python API](#9-python-api)
10. [Troubleshooting](#10-troubleshooting)

---

## 1. Installation

Requires **Python 3.10+**. Using a virtual environment (`venv`) is recommended so dependencies remain isolated and the `light-beam` CLI is automatically placed on `PATH` when activated (avoiding user `Scripts` / `bin` directory `PATH` issues).

```bash
git clone https://github.com/sbelal/light-beam.git
cd light-beam

python -m venv .venv

# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .\.venv\Scripts\Activate.ps1

pip install -e .
```

Verify the CLI is available:

```bash
light-beam --help
```

To install development/test tools as well:

```bash
pip install -e ".[dev]"
pytest -v
```

---

## 2. Workflow 1: Single File Transfer

Best when you want to transfer one file (such as a Python script, config file, or small binary) by hand with your phone camera.

### Step 1 — Encode on Machine A

```bash
light-beam encode src/my_script.py -o ./encoded_frames
```

This creates:
- One or more `1920×1080` PNG images (`my_script.py_frame_001_of_002.png`, ...), each encoding the filename, relative path, series number (`1/2`, `2/2`), file size, SHA-256 digest, and Reed-Solomon parity tiles.
- A self-contained fullscreen HTML slideshow viewer (`my_script.py_viewer.html`).

Optional path overrides:
- `--path custom/dir/my_script.py` — embed a specific logical relative path.
- `--base-dir /path/to/repo` — compute the embedded path relative to a repo root.
- `--width 1280 --height 720` — generate smaller frames (any size up to `1920×1080`).
- `--video beam.mp4 --fps 8 --loops 2` — export a crisp playable video file directly (uses `ffmpeg` H.264 CRF 12 when available, with OpenCV fallback) instead of loose PNGs.

### Step 2 — Display & Photograph

Open `my_script.py_viewer.html` in a browser on Machine A, press **`F`** for fullscreen, and photograph each frame with your phone camera (use Arrow keys or Space to advance).

### Step 3 — Decode on Machine B

Transfer the photos to Machine B and run:

```bash
light-beam unpack ./phone_photos -o ./restored
```

`light-beam` restores `./restored/src/my_script.py` and verifies its SHA-256 checksum automatically.

---

## 3. Workflow 2: Automated Codebase Transfer (Air-Gap Mode)

Use this mode when Machine A (sender) and your phone/camera have **zero network connectivity** (true air gap / Airplane Mode).

### Step 1 — Start the Sender Display on Machine A

```bash
# High-throughput archive beam (pre-renders PNGs in parallel to a temp store and swaps
# frames client-side on monitor vsync at 5–10+ fps for video-stream capture):
light-beam serve ./my-project --mode archive --profile dense --port 8765 --interval 0.15 --autoplay

# Per-file mode (each file gets its own frames inside the whole-set sequence):
light-beam serve ./my-project --port 8765 --interval 0.25 --autoplay
```

Open `http://localhost:8765/` on Machine A's monitor and press **`F`** for fullscreen. Once upfront parallel pre-rendering finishes, the browser drives frame swaps locally on a `<canvas>` using a bounded `ImageBitmap` prefetch window synced to `requestAnimationFrame` (zero per-frame network round-trips). The compact control bar sits below the frame and never overlaps the 1080p QR canvas; it auto-hides during fullscreen or playback. By default, playback loops continuously so any frame missed on pass 1 is automatically picked up on subsequent passes.

Filtering options:
- **Automatic `.gitignore` exclusion**: When a Git repository (`.git`) is detected for the beamed path, files and folders matched by `.gitignore` (including nested `.gitignore` files and `.git/info/exclude`) are excluded automatically. Pass `--no-gitignore` to disable `.gitignore` filtering.
- Default ignored directories: `.git`, `__pycache__`, `.pytest_cache`, `node_modules`, `.venv`, `venv`, `dist`, `build`, `.idea`, `.vscode`, `*.pyc`, `.DS_Store`.
- Pass `--include '*.py' --include '*.toml'` to beam only matching files.
- Pass `--exclude '*.bin' --exclude 'tests'` to skip additional patterns.
- Pass `--no-default-ignore` to include both default-ignored directories and `.gitignore` matches.

### Step 2 — Capture Automatically

Choose whichever capture client fits your setup:

- **Native Android App** *(recommended — see [ANDROID_GUIDE.md](ANDROID_GUIDE.md))*:
  1. Place the phone on a stand/tripod pointed at Machine A's monitor (even in Airplane Mode).
  2. Tap the monitor in the viewfinder to lock focus.
  3. Select **Air-Gap Auto-Watch** and tap **Start Auto Capture**.
  4. The app detects every slide change, waits for the monitor to settle, snaps a full-res JPEG, and suppresses duplicates.
  5. When done, tap **Share ZIP** to save `light-beam-snapshots-*.zip` to Downloads and share it to Machine B.

- **Phone Browser PWA (`/capture`)**:
  - Open `https://<host>:8765/capture` (or export offline via `light-beam export-mobile-app`), choose **Air-Gap Auto-Watch**, tap **Start Automated Capture**, then tap **Download Snapshots (.zip)**.

- **Python Webcam Client (Second Laptop / USB Camera)**:
  ```bash
  light-beam capture --camera 0 --zip snapshots.zip
  ```
  Watches the monitor with OpenCV, auto-snaps every settled frame, shows live decode progress in the terminal, and saves `snapshots.zip`. Add `--unpack-dir ./restored` to unpack immediately on completion.

---

## 4. Workflow 3: Automated Codebase Transfer (Server-Synced Mode)

When your capture device can reach the Sender Server on a local network (e.g., staging Wi-Fi or USB tethering), the client can **drive the sender deterministically** frame `1 → N` so every frame is captured exactly once with zero missed transitions.

1. Start the Sender Server on Machine A:
   ```bash
   light-beam serve ./my-project --port 8765
   # Add --https if opening /capture in a mobile browser over LAN Wi-Fi
   # (The native Android app works over plain HTTP without --https!)
   ```
   Open `http://localhost:8765/` fullscreen (`F`) on Machine A's monitor.

2. Start synced capture on your client:
   - **Android App**: Select **Synced Server Beam**, enter `http://<machine-a-ip>:8765`, set settle delay (default `450` ms), and tap **Start Auto Capture**.
   - **Mobile Browser (`/capture`)**: Select **Synced Auto-Beam**, enter the sender URL, and tap **Start Automated Capture**.
   - **Python Webcam Client**:
     ```bash
     light-beam capture --server http://<machine-a-ip>:8765 --zip snapshots.zip --unpack-dir ./restored
     ```
     In Python synced mode, the client also **verifies each snapshot immediately** with `zxing-cpp` and automatically retries up to 3 times if glare or blur obscured a frame before advancing to the next slide.

---

## 5. Unzipping Captured Images on the Receiving Machine

Once your photos or `light-beam-snapshots.zip` are on Machine B:

### Option A — CLI (`unpack` / `unzip`)

```bash
# Works with a snapshot ZIP, recorded video (.mp4/.mov/.webm/.avi), photo folder, or images
light-beam unpack light-beam-snapshots.zip -o ./restored_codebase
light-beam unpack monitor_recording.mp4 -o ./restored_codebase

# `unzip` is an alias for `unpack`
light-beam unzip ./phone_photos -o ./restored_codebase --overwrite
```

Useful flags:
- `--flat` — write all recovered files into `-o` directly, ignoring subdirectories.
- `--overwrite` — overwrite existing files in `-o`.
- `--no-extract-archive` — keep `.lightbeam.tar.gz` bundles intact instead of auto-extracting them.
- `--workers 8` — control parallel decoding threads (defaults to auto).

### Option B — Web Unzipper UI (`/unpack`)

```bash
light-beam web --port 8765
```

Open `http://localhost:8765/unpack` in your browser:
1. Drag and drop your camera photos or `light-beam-snapshots.zip`.
2. Review the decoded transfer table (file path, byte size, frame count `N/N`, SHA-256 prefix, and `VERIFIED` status).
3. If any frame was missing, simply drop extra retry photos into the same browser session — `light-beam` merges tiles across uploads automatically.
4. Click **Download All Restored Files (.zip)** or download individual files directly.

---

## 6. Choosing a Density Profile

| Profile | Grid | QR Version | Module Size (1080p) | QR ECC | Erasure Tolerance | Approx. Source Code / Frame |
|---|---|---|---|---|---|---|
| `robust` | 4×2 | v7 | **8 px/module** | Q (25%) | Lose any **2 full QR tiles** | ~1.5 KB |
| `balanced` *(default)* | 4×2 | v10 | **7 px/module** | M (15%) | Lose any **1 full QR tile** | ~4–5 KB |
| `dense` | 4×2 | v14 | **5 px/module** | M (15%) | Lose any **1 full QR tile** | ~8–10 KB |

- Start with **`balanced`** — it works reliably across most 1080p/4K monitors and modern phone cameras at 0.5–1.2 m distance.
- Switch to **`robust`** if you have a small laptop screen, lower-resolution camera, harsh overhead glare, or need to shoot from further away.
- Use **`dense`** when the camera is mounted steadily close-up on a sharp monitor for maximum transfer speed.

---

## 7. Best Practices for Photographing a Monitor

- **Fill the viewfinder**: Position the phone so the 1080p frame occupies ~70–85% of the camera image with all 4 corner fiducial squares visible.
- **Avoid direct glare**: Tilt the laptop screen slightly downward or turn off bright lights directly behind you. Even if glare hits 1 full QR tile (or 2 in `robust` mode), Reed-Solomon parity recovers it automatically.
- **Moderate monitor brightness**: ~60–80% screen brightness prevents camera sensor blow-out (blooming white pixels into adjacent black QR modules).
- **Keep the phone steady**: For multi-file codebase transfers, lean the phone against a stand or mug and tap the monitor in the viewfinder to lock focus.
- **Retry shots merge automatically**: If a single frame still reports missing tiles during `unpack`, take one extra photo of just that frame from a slightly different angle and pass it alongside the original photos — `light-beam` merges the readable tiles from both shots.

---

## 8. CLI Command Reference

| Command | Purpose |
|---|---|
| `light-beam encode <file_or_dir...> -o <dir>` | Encode file(s) or a codebase directory into ≤1080p PNG images |
| `light-beam serve <file_or_dir...> [--port 8765]` | Start Sender Server (fullscreen 1080p display, SSE sync API, `/capture`, `/unpack`) |
| `light-beam web [--port 8765] [--https]` | Start Web Client & Unzipper (`/capture` + `/unpack`) without a sender codebase |
| `light-beam capture [--server URL] [--camera 0]` | Python automated webcam capture client (synced or pure air-gap) |
| `light-beam unpack <inputs...> -o <dir>` | Parallel decoder for photos, folders, and snapshot `.zip` files (alias: `unzip`) |
| `light-beam decode <inputs...> -o <dir>` | Decode individual photos or folders of photos |
| `light-beam inspect <images...>` | Inspect embedded filename, path, series `X/N`, transfer ID, and tile health |
| `light-beam simulate-camera <in.png> <out.jpg>` | Generate a realistic simulated smartphone photo of a monitor for testing |
| `light-beam export-mobile-app -o <file.html>` | Export a standalone single-file offline HTML camera capture app |

---

## 9. Python API

```python
from light_beam import (
    build_beam_plan,
    encode_file,
    decode_images,
    unpack_sources,
    scan_image,
)

# Encode a single file
enc = encode_file("src/app.py", output_dir="./frames", profile_name="balanced")
print(enc.total_frames, enc.sha256_hex)

# Plan a multi-file codebase beam
plan = build_beam_plan(["./my-repo"], mode="archive", profile_name="balanced")
png_bytes = plan.render_frame_png(0)

# Inspect a single camera photo
report = scan_image("./photos/IMG_0001.JPG")
for (tid, f_idx), fb in report.frames_reconstructed.items():
    print(fb.metadata.file_path, f"{fb.metadata.frame_index + 1}/{fb.metadata.total_frames}")

# Parallel unpack from a snapshot ZIP or photo folder
res = unpack_sources(["./light-beam-snapshots.zip"], output_dir="./restored", overwrite=True)
print([str(p) for p in res.all_restored_files])
```

---

## 10. Troubleshooting

- **`light-beam` is not recognized / command not found**: Activate your virtual environment (`source .venv/bin/activate` on macOS/Linux, or `.\.venv\Scripts\Activate.ps1` on Windows PowerShell) so its `bin`/`Scripts` folder is on `PATH`. If you installed into the global user site-packages without a `venv`, add the user `Scripts` (Windows) or `~/.local/bin` (macOS/Linux) directory to `PATH`.
- **"Camera API unavailable" in mobile browser over Wi-Fi**: Browsers require HTTPS for `getUserMedia` on non-localhost IPs. Start the server with `--https` (`light-beam serve ./repo --https`), accept the local self-signed cert once, or install the native Android app ([ANDROID_GUIDE.md](ANDROID_GUIDE.md)) which works over plain HTTP and in Airplane Mode.
- **Frames report `INCOMPLETE` after decoding**: Run `light-beam inspect <photo.jpg>` to see how many tiles decoded (e.g., `5/8`, need `>= 7`). Retake a photo of just the missing frame number(s) with slightly less glare or switch to `--profile robust`, then pass both old and new photos together to `light-beam unpack`.
- **Air-gap auto-capture snaps too early or misses fast slides**: Increase the sender's `--interval` (e.g., `2.5`–`3.0` seconds) or lower the client's settle delay slightly (`350`–`450` ms).
- **Output file already exists**: Pass `--overwrite` to `unpack` / `decode` or choose a fresh `-o` directory.
