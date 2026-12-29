# light-beam User Guide

This guide walks through every way to use `light-beam` — from installing the zero-Python Desktop App, to encoding a single file or optical video, to automatically beaming an entire codebase across an air gap and unpacking captured images or phone videos on another machine.

---

## Table of Contents

1. [Installation](#1-installation)
2. [Using the Desktop App (`light-beam app`)](#2-using-the-desktop-app-light-beam-app)
3. [Workflow 1: Single File Transfer](#3-workflow-1-single-file-transfer)
4. [Workflow 2: Automated Codebase Transfer (Air-Gap Mode)](#4-workflow-2-automated-codebase-transfer-air-gap-mode)
5. [Workflow 3: Automated Codebase Transfer (Server-Synced Mode)](#5-workflow-3-automated-codebase-transfer-server-synced-mode)
6. [Unzipping Captured Images & Videos on the Receiving Machine](#6-unzipping-captured-images--videos-on-the-receiving-machine)
7. [Choosing a Density Profile & Inter-Frame Repair Settings](#7-choosing-a-density-profile--inter-frame-repair-settings)
8. [Best Practices for Photographing a Monitor](#8-best-practices-for-photographing-a-monitor)
9. [CLI Command Reference](#9-cli-command-reference)
10. [Python API](#10-python-api)
11. [Troubleshooting](#11-troubleshooting)

---

## 1. Installation

### Option A — Zero-Python Standalone Desktop App & CLI (Recommended)

The simplest setup requires **no Python installation**. Each official release ships a single portable dual-mode executable per operating system (`light-beam-windows-x64.exe`, `light-beam-linux-x64`, `light-beam-macos-arm64`):

- **Direct Download**: Download the binary for your OS from [GitHub Releases](https://github.com/sbelal/light-beam/releases) and **double-click** it to open the Desktop App (or invoke it from any terminal with CLI subcommands).
- **One-Line Installer** (downloads the latest release, verifies its SHA-256 checksum against `SHA256SUMS.txt`, and places `light-beam` on your `PATH`):

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/sbelal/light-beam/main/scripts/install.ps1 | iex
```

```bash
# macOS (Apple Silicon) / Linux (x64)
curl -fsSL https://raw.githubusercontent.com/sbelal/light-beam/main/scripts/install.sh | sh
```

Verify the standalone binary:

```bash
light-beam --help
```

### Option B — From Source (Python 3.10+ with `venv`)

If you prefer running from source or contributing to the codebase, use a virtual environment (`venv`) so dependencies stay isolated and the `light-beam` CLI is automatically placed on `PATH` when activated:

```bash
git clone https://github.com/sbelal/light-beam.git
cd light-beam

python -m venv .venv

# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .\.venv\Scripts\Activate.ps1

# Core CLI + Web Server:
pip install -e .

# Add native Desktop App (pywebview):
pip install -e ".[desktop]"
```

Verify the CLI and test suite:

```bash
light-beam --help

# Optional development/test tools:
pip install -e ".[dev]"
pytest -v
```

### Option C — Building Your Own Standalone Single-File Binary Locally

```bash
pip install -e ".[packaging]"
python packaging/build_binary.py --smoke-test
```

This builds `dist/light-beam` (or `dist/light-beam.exe` on Windows) and runs automated zero-Python smoke checks (`--help`, `app --help`, `encode` → `unpack` SHA-256 round-trip, and live `serve` endpoint verification).

---

## 2. Using the Desktop App (`light-beam app`)

The Desktop App embeds the full live `light-beam` FastAPI/uvicorn server directly inside a native OS WebView (`pywebview` — WebView2 on Windows, WKWebView on macOS, WebKitGTK on Linux). It renders the ≤1080p QR frames directly in its window **and** simultaneously exposes the HTTP/SSE control API so a phone or second laptop can control playback remotely.

### Launching

- **Standalone Binary**: Double-click `light-beam.exe` / `light-beam`, or run `light-beam` with no arguments, or run `light-beam app`.
- **From Source**: Run `light-beam app` (or `light-beam gui`).
- **Pre-load a project immediately**:
  ```bash
  light-beam app ./my-project --mode archive --profile dense --autoplay
  ```
- **Enable HTTPS for mobile browser LAN camera access**:
  ```bash
  light-beam app --https
  ```

### Key Desktop Studio Features

1. **Native File & Folder Picker**: Click **Select Folder** or **Select Files** to choose any codebase or file using your OS native dialog (or type/paste a path directly).
2. **Beam Configuration**: Choose **Mode** (`archive` for whole codebases or `per-file`), **Profile** (`robust`, `balanced`, `dense`), **Interval** (down to `50 ms` / 20 fps), **Inter-Frame Repair Ratio** (`0.25` default), and `.gitignore` filtering.
3. **Fullscreen Optical Playback + Wake-Lock**: Click **Load & Beam**, wait briefly for parallel temp-store PNG pre-rendering to finish, and press **`F`** (or click **Fullscreen**) to display the full 1080p QR canvas. While the Desktop App window is open, `light-beam` automatically prevents OS screen sleep so long codebase transfers are never interrupted.
4. **LAN Pairing QR Code**: Click **LAN / Pair** in the toolbar to display your machine's local network URL and a scannable QR code. Scan it with your phone to jump straight to `/capture` or enter the URL in the Android app for synced playback control (`POST /api/control` + SSE `/api/events`).
5. **Optical Video Export**: Click **Export Video (.mp4)** inside the Studio to render the active beam directly to a playable `.mp4` / `.avi` file without opening a terminal.
6. **Built-in Capture & Unpack Tabs**: Switch to **Unpack** (`/unpack`) to drag-and-drop snapshot ZIPs, photos, or recorded `.mp4` videos on Machine B, or **Capture** (`/capture`) to test webcam capture with live offline WASM decoding.

---

## 3. Workflow 1: Single File Transfer

Best when you want to transfer one file (such as a Python script, config file, or small binary) by hand with your phone camera.

### Step 1 — Encode on Machine A

```bash
light-beam encode src/my_script.py -o ./encoded_frames
```

This creates:
- One or more `1920×1080` PNG images (`my_script.py_frame_001_of_002.png`, ...), each encoding the filename, relative path, series number (`1/2`, `2/2`), whole-set index, file size, SHA-256 digest, and Reed-Solomon parity tiles.
- A self-contained fullscreen HTML slideshow viewer (`my_script.py_viewer.html`).

Optional overrides:
- `--path custom/dir/my_script.py` — embed a specific logical relative path.
- `--base-dir /path/to/repo` — compute the embedded path relative to a repo root.
- `--width 1280 --height 720` — generate smaller frames (any size up to `1920×1080`).
- `--video beam.mp4 --fps 8 --loops 2` — export a crisp playable video file directly (uses `ffmpeg` H.264 CRF 12 when available, with OpenCV fallback) instead of loose PNGs.

### Step 2 — Display & Photograph

Open `my_script.py_viewer.html` in a browser on Machine A (or load the file in `light-beam app`), press **`F`** for fullscreen, and photograph each frame with your phone camera (use Arrow keys or Space to advance).

### Step 3 — Decode on Machine B

Transfer the photos to Machine B and run:

```bash
light-beam unpack ./phone_photos -o ./restored
```

`light-beam` restores `./restored/src/my_script.py` and verifies its SHA-256 checksum automatically.

---

## 4. Workflow 2: Automated Codebase Transfer (Air-Gap Mode)

Use this mode when Machine A (sender) and your phone/camera have **zero network connectivity** (true air gap / Airplane Mode).

### Step 1 — Start the Sender Display on Machine A

Use either the **Desktop App** (`light-beam app ./my-project --mode archive --profile dense --autoplay`) or the headless **Sender Server**:

```bash
# High-throughput archive beam (pre-renders PNGs in parallel to a temp store and swaps
# frames client-side on monitor vsync at 5–10+ fps for video-stream capture):
light-beam serve ./my-project --mode archive --profile dense --port 8765 --interval 0.15 --autoplay

# Per-file mode (each file gets its own frames inside the whole-set sequence):
light-beam serve ./my-project --port 8765 --interval 0.25 --autoplay
```

Open `http://localhost:8765/` on Machine A's monitor and press **`F`** for fullscreen. Once upfront parallel pre-rendering finishes, the browser drives frame swaps locally on a `<canvas>` using a bounded `ImageBitmap` prefetch window synced to `requestAnimationFrame` (zero per-frame network round-trips). The compact control bar sits below the frame and never overlaps the 1080p QR canvas; it auto-hides during fullscreen or playback. By default, playback loops continuously and appends systematic `LBR1` inter-frame repair frames (`--repair-ratio 0.25`) so dropped frames are repaired immediately or picked up on subsequent passes.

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
  4. CameraX 1080p `ImageAnalysis` captures settled video-stream frames with zero still-shutter lag and suppresses duplicates.
  5. When done, tap **Share ZIP** to save `light-beam-snapshots-*.zip` to Downloads and share it to Machine B.

- **Phone Browser PWA (`/capture`)**:
  - Open `https://<host>:8765/capture` (or export offline via `light-beam export-mobile-app`), choose **Air-Gap Auto-Watch**, and enable **Live WASM Decode** (on by default when supported) to decode QR frames, run GF(256) intra/inter-frame Reed-Solomon repair, verify SHA-256 on-device, stop automatically at 100%, and download the restored files directly — or download raw `light-beam-snapshots.zip`.

- **Plain Phone Video Recording**:
  - Simply record a 30/60fps 1080p/4K video of the monitor playing the beam (or exported `--video beam.mp4`), copy the `.mp4`/`.mov` file to Machine B, and pass it directly to `light-beam unpack recording.mp4 -o ./restored`.

- **Python Webcam Client (Second Laptop / USB Camera)**:
  ```bash
  light-beam capture --camera 0 --unpack-dir ./restored --no-save-snapshots
  # Or also keep a portable snapshot archive:
  light-beam capture --camera 0 --zip snapshots.zip --unpack-dir ./restored
  ```
  Watches the monitor with OpenCV, decodes candidate frames in parallel directly in memory, repairs missing frames with `LBR1`, and stops automatically as soon as every file in the set passes SHA-256 verification.

---

## 5. Workflow 3: Automated Codebase Transfer (Server-Synced Mode)

When your capture device can reach the Sender Server (or Desktop App) on a local network (e.g., staging Wi-Fi or USB tethering), the client can **drive the sender deterministically** frame `1 → N` so every frame is captured with zero missed transitions.

1. Start the Sender on Machine A (either `light-beam app ./my-project` or `light-beam serve ./my-project --port 8765`; add `--https` if opening `/capture` in a mobile browser over LAN Wi-Fi — the native Android app works over plain HTTP without `--https`).
   Press **`F`** for fullscreen on Machine A's monitor.

2. Start synced capture on your client:
   - **Android App**: Select **Synced Server Beam**, enter `http://<machine-a-ip>:8765` (from the Desktop App's **LAN / Pair** panel), set settle delay (default `450` ms), and tap **Start Auto Capture**.
   - **Mobile Browser (`/capture`)**: Scan the **LAN / Pair** QR code, select **Synced Auto-Beam**, and tap **Start Automated Capture**.
   - **Python Webcam Client**:
     ```bash
     light-beam capture --server http://<machine-a-ip>:8765 --zip snapshots.zip --unpack-dir ./restored
     ```
     In Python synced mode, the client also **verifies each snapshot immediately** with `zxing-cpp` and automatically retries up to 3 times if glare or blur obscured a frame before advancing to the next slide.

---

## 6. Unzipping Captured Images & Videos on the Receiving Machine

Once your photos, recorded video, or `light-beam-snapshots.zip` are on Machine B:

### Option A — CLI (`unpack` / `unzip`)

```bash
# Works with a snapshot ZIP, recorded video (.mp4/.mov/.webm/.mkv/.avi/.m4v), photo folder, or images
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

### Option B — Desktop App or Web Unzipper UI (`/unpack`)

Open the **Unpack** tab in `light-beam app`, or run:

```bash
light-beam web --port 8765
```

Open `http://localhost:8765/unpack` in your browser:
1. Drag and drop your camera photos, recorded `.mp4`/`.webm`/`.mov` video, or `light-beam-snapshots.zip`.
2. Review the decoded transfer table (file path, byte size, frame count `N/N`, SHA-256 prefix, and `VERIFIED` status).
3. If any frame was missing, simply drop extra retry photos into the same browser session — `light-beam` merges tiles and applies inter-frame RS repair across uploads automatically.
4. Click **Download All Restored Files (.zip)** or download individual files directly.

---

## 7. Choosing a Density Profile & Inter-Frame Repair Settings

| Profile | Grid | QR Version | Module Size (1080p) | QR ECC | Intra-Frame Tolerance | Approx. Source Code / Frame |
|---|---|---|---|---|---|---|
| `robust` | 4×2 | v7 | **8 px/module** | Q (25%) | Lose any **2 full QR tiles** | ~1.5 KB |
| `balanced` *(default)* | 4×2 | v10 | **7 px/module** | M (15%) | Lose any **1 full QR tile** | ~4–5 KB |
| `dense` | 4×2 | v14 | **5 px/module** | M (15%) | Lose any **1 full QR tile** | ~8–10 KB |

- Start with **`balanced`** — it works reliably across most 1080p/4K monitors and modern phone cameras at 0.5–1.2 m distance.
- Switch to **`robust`** if you have a small laptop screen, lower-resolution camera, harsh overhead glare, or need to shoot from further away.
- Use **`dense`** when the camera is mounted steadily close-up on a sharp monitor for maximum transfer speed.

### Inter-Frame Repair (`LBR1`) Tuning

- **`--repair-ratio` (default `0.25`)**: Appends +25% GF(256) Reed-Solomon parity frames after all systematic source frames. On a clean capture pass, overhead is **0%** because live decoders finish as soon as the source frames complete; if up to $P$ frames in a stripe are dropped due to camera autofocus hunting or frame skipping, the repair tail recovers them immediately without waiting for a second full loop. Set `--repair-ratio 0` to disable repair frames completely.
- **`--stripe-size` (default `32`, range `2..192`)**: Number of source frames grouped into each independent Reed-Solomon stripe. Smaller stripes recover faster with lower memory overhead; larger stripes tolerate longer continuous burst drops (e.g., someone walking in front of the camera).

---

## 8. Best Practices for Photographing a Monitor

- **Fill the viewfinder**: Position the phone so the 1080p frame occupies ~70–85% of the camera image with all 4 corner fiducial squares visible.
- **Avoid direct glare**: Tilt the laptop screen slightly downward or turn off bright lights directly behind you. Even if glare hits 1 full QR tile (or 2 in `robust` mode), Reed-Solomon parity recovers it automatically.
- **Moderate monitor brightness**: ~60–80% screen brightness prevents camera sensor blow-out (blooming white pixels into adjacent black QR modules).
- **Keep the phone steady**: For multi-file codebase transfers, lean the phone against a stand or mug and tap the monitor in the viewfinder to lock focus.
- **Retry shots merge automatically**: If a single frame still reports missing tiles during `unpack`, take one extra photo of just that frame from a slightly different angle and pass it alongside the original photos — `light-beam` merges the readable tiles from both shots.

---

## 9. CLI Command Reference

Run `light-beam <command> --help` for the full list of arguments and acceptable ranges for any subcommand.

| Command | Purpose & Key Options |
|---|---|
| `light-beam` *(no args)* / `light-beam app [inputs...]` | Launch the native Desktop App (alias: `gui`). Supports `--port`, `--https`, `--mode`, `--profile`, `--interval`, `--autoplay`, `--repair-ratio`, `--stripe-size`, `--no-gitignore`. |
| `light-beam encode <file_or_dir...> -o <dir>` | Encode file(s) or a codebase into ≤1080p PNGs + viewer, or export an optical video with `--video beam.mp4 --fps 8 --loops 2`. Supports `--mode`, `--profile`, `--repair-ratio`, `--stripe-size`, `--no-gitignore`, `--include`, `--exclude`. |
| `light-beam serve <file_or_dir...> [--port 8765]` | Start the Sender Server (parallel temp-store PNG pre-rendering, fullscreen 1080p vsync canvas, SSE sync API, `/capture`, `/unpack`). Supports `--interval` (min `0.05`s), `--autoplay`, `--no-loop`, `--https`, `--no-prerender`, `--render-workers`, `--mode`, `--profile`, `--repair-ratio`, `--stripe-size`. |
| `light-beam web [--port 8765] [--https]` | Start the Web Studio & Unzipper (`/`, `/capture`, `/unpack`) without pre-loading a sender codebase. |
| `light-beam capture [--server URL] [--camera 0]` | Automated Python webcam / video-file capture client (synced or pure air-gap video-stream). Supports `--zip`, `--unpack-dir`, `--workers`, `--stable-frames`, `--no-save-snapshots`, `--settle`, `--no-verify`, `--timeout`. |
| `light-beam unpack <inputs...> -o <dir>` | Parallel decoder for photos, recorded videos (`.mp4`/`.mov`/`.webm`/`.mkv`/`.avi`), folders, and snapshot `.zip` files (alias: `unzip`). Supports `--flat`, `--overwrite`, `--no-extract-archive`, `--workers`. |
| `light-beam decode <inputs...> -o <dir>` | Decode individual photos or folders of photos (supports `--flat`, `--overwrite`). |
| `light-beam inspect <images...>` | Inspect embedded filename, path, file series `X/N`, whole-set `K/M`, transfer ID, and tile health. |
| `light-beam simulate-camera <in.png> <out.jpg>` | Generate a realistic simulated smartphone photo of a monitor for testing. |
| `light-beam export-mobile-app -o <file.html>` | Export a standalone single-file offline HTML camera capture app. |

---

## 10. Python API

```python
from light_beam import (
    build_beam_plan,
    encode_file,
    export_beam_video,
    decode_images,
    unpack_sources,
    scan_image,
)

# Encode a single file
enc = encode_file("src/app.py", output_dir="./frames", profile_name="balanced")
print(enc.total_frames, enc.sha256_hex)

# Plan a multi-file codebase beam with inter-frame RS repair
plan = build_beam_plan(
    ["./my-repo"],
    mode="archive",
    profile_name="balanced",
    repair_ratio=0.25,
    stripe_size=32,
)
png_bytes = plan.render_frame_png(0)

# Export a playable optical video directly
export_beam_video(plan, "beam.mp4", fps=8.0, loops=2)

# Inspect a single camera photo
report = scan_image("./photos/IMG_0001.JPG")
for (tid, f_idx), fb in report.frames_reconstructed.items():
    print(fb.metadata.file_path, f"{fb.metadata.frame_index + 1}/{fb.metadata.total_frames}")

# Parallel unpack from a snapshot ZIP, recorded video, or photo folder
res = unpack_sources(["./light-beam-snapshots.zip"], output_dir="./restored", overwrite=True)
print([str(p) for p in res.all_restored_files])
```

---

## 11. Troubleshooting

- **`light-beam` is not recognized / command not found**:
  - **Standalone binary**: Run the one-line installer (`install.ps1` / `install.sh`) and open a new terminal window, or invoke the downloaded binary directly by path.
  - **Source install**: Activate your virtual environment (`source .venv/bin/activate` on macOS/Linux, or `.\.venv\Scripts\Activate.ps1` on Windows PowerShell) so its `bin`/`Scripts` folder is on `PATH`.
- **Windows SmartScreen / macOS Gatekeeper warning on standalone binary**:
  - Community release binaries are currently unsigned. On Windows, click **More info → Run anyway** after verifying the file against `SHA256SUMS.txt`. On macOS, clear the quarantine attribute after verifying the checksum:
    ```bash
    xattr -d com.apple.quarantine ~/.local/bin/light-beam
    ```
- **Linux Desktop App fails to open native window**:
  - `light-beam app` uses the system's WebKitGTK runtime on Linux. On Ubuntu/Debian, ensure `gir1.2-webkit2-4.1` (or `gir1.2-webkit2-4.0`) and `gir1.2-gtk-3.0` are installed. All CLI commands (`serve`, `encode`, `unpack`, `web`) work headlessly without GTK.
- **Port `8765` is already in use**:
  - The Desktop App automatically selects an available ephemeral port if `8765` is occupied and displays the active URL in its **LAN / Pair** panel. For CLI `serve` or `web`, pass `--port <other_port>`.
- **"Camera API unavailable" in mobile browser over Wi-Fi**:
  - Browsers require HTTPS for `getUserMedia` on non-localhost IPs. Start with `--https` (`light-beam app --https` or `light-beam serve ./repo --https`), accept the local self-signed cert once, or install the native Android app ([ANDROID_GUIDE.md](ANDROID_GUIDE.md)) which works over plain HTTP and in Airplane Mode.
- **Frames report `INCOMPLETE` after decoding**:
  - Run `light-beam inspect <photo.jpg>` to see how many tiles decoded (e.g., `5/8`, need `>= 7`). Retake a photo of just the missing frame number(s) with slightly less glare or switch to `--profile robust`, then pass both old and new photos together to `light-beam unpack`.
- **Air-gap auto-capture snaps too early or misses fast slides**:
  - Increase the sender's `--interval` (e.g., `0.25`–`0.5` seconds for video capture, or `2.0`–`3.0` seconds for still-shutter mode) or keep `--repair-ratio 0.25` enabled so dropped frames are recovered automatically.
- **Output file already exists**: Pass `--overwrite` to `unpack` / `decode` or choose a fresh `-o` directory.
