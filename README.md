# light-beam

**Transfer files and entire codebases by light.**

`light-beam` converts single files (such as Python scripts or binaries) or entire project repositories into **≤ 1080p** camera-scannable images (monochrome 8-tile or 3-channel RGB 24-tile color multiplexing) engineered for monitor-to-phone photography, pairs with automated camera capture clients (**installable Mobile PWA / HTML app with OPFS disk-backed spooling and offline WASM live decoding**, and **Python webcam client**), and unzips captured photo bundles or recorded videos back into the exact original directory tree with **SHA-256** verification.

Runs as a **zero-Python single-file Desktop App & CLI** on Windows, Linux, and macOS — or from source via Python 3.10+.

```text
Machine A (Sender)                    Phone / Camera Client                      Machine B (Receiver)
──────────────────                    ─────────────────────                      ────────────────────
light-beam Desktop App (double-click) Mobile PWA (/capture + OPFS + WASM)  ──►   Direct on-device verified .zip
OR light-beam serve ./my-repo   ──►   OR Raw Phone Video (.mp4/.mov)             OR light-beam unzip recording.mp4 -o ./out
Embeds live server + 1080p QR canvas  OR Python Webcam (light-beam capture)      OR Desktop / Web Unzipper UI (/unpack)
(up to 30fps loop + LAN Pairing QR)   Zero-drop disk spool + live RS decode      Parallel decode + RS recovery + SHA-256
```

## Documentation & User Guides

- **[User Guide](docs/USER_GUIDE.md)** — Complete walkthrough for zero-Python installation, the native Desktop App (`light-beam app`), single-file transfer, codebase beaming, video export/unpack, photography best practices, CLI reference, Python API, and troubleshooting.
- **[Mobile Capture Guide](docs/ANDROID_GUIDE.md)** — Installing and using the offline Mobile PWA (`/capture`) on Android Chrome and iOS Safari.
- **[Protocol & Architecture Spec](docs/PROTOCOL.md)** — Wire format (`LBF2` / `LBR1`), RFC 9285 Base45 QR Alphanumeric encoding, intra-frame & inter-frame Reed-Solomon erasure coding, 1080p canvas layout, multi-pass camera decoder, and HTTP/Studio API.

---

## Key Features

- **Cross-Platform Desktop App & Zero-Python Single-File Distribution**: One standalone portable binary per OS (`light-beam-windows-x64.exe`, `light-beam-linux-x64`, `light-beam-macos-arm64`) — **no Python installation required**.
  - **Double-click (or run `light-beam` / `light-beam app`)**: Opens the native OS WebView Desktop Studio (`pywebview`) with an **embedded live FastAPI/uvicorn server**, native folder/file picker, automatic OS display wake-lock, LAN Pairing QR code for instant phone sync, fullscreen 1080p QR rendering (`F`), optical `.mp4` export, and integrated `/capture` + `/unpack` views.
  - **Pass CLI flags (e.g. `light-beam encode ...`, `light-beam serve ...`, `light-beam unpack ...`)**: Executes the exact same high-throughput CLI headlessly from any terminal or script.
- **Strictly ≤ 1080p Camera-Resilient Images**: 4×2 grid of Base45 Alphanumeric QR tiles (5–8 screen pixels per module, 4-module white quiet zones) + 4 concentric corner fiducial markers + human-readable header/footer bar.
- **Self-Describing Every Frame (File & Whole-Set Tracking)**: Every image independently encodes the **file name**, **relative file path**, **file series (`frame X / N`)**, **whole-set sequential position (`set K / M` + shared Set ID)**, transfer ID, file size, compression mode, and full **SHA-256** digest — so clients that start capturing mid-playback and wrap around on loop know exact set completion and automatically pick up any missed frames.
- **Three Layers of Error Correction**:
  1. Per-tile **QR Reed-Solomon ECC** (15%–25%) + **IEEE CRC-32** packet rejection.
  2. **Intra-frame cross-tile Reed-Solomon parity** (survives losing 1 full QR tile in `balanced`/`dense` or 2 full tiles in `robust` from glare or blur in a single shot).
  3. **Inter-frame systematic Reed-Solomon repair stripes (`LBR1`)** — emits all $M$ systematic source frames first (0% overhead on a clean pass), followed by a bounded round-robin repair tail (`--repair-ratio 0.25` default, `--stripe-size 32`) that immediately repairs skipped/dropped frames without waiting for a second playback loop.
- **Multi-Pass Camera Photo Decoder**: EXIF orientation handling, de-moiré smoothing, CLAHE illumination equalization, QR-corner & fiducial perspective dewarping, per-tile ROI adaptive thresholding, and **multi-photo tile merging** across retries.
- **Whole-Codebase Beaming**: Supports both `--mode per-file` (each file carries its own metadata & frame series inside the numbered whole-set sequence) and `--mode archive` (packs an entire repo into a compressed `.lightbeam.tar.gz` beam for 10–15× fewer frames and auto-extracts safely on unpack). Automatically excludes `.gitignore` entries whenever a Git repository is detected (override with `--no-gitignore`).
- **Automated High-Throughput Video-Stream Capture Clients**:
  - **Mobile Browser PWA (`/capture`)**: Installable offline web app with an off-main-thread **OPFS Disk-Backed Compressed Frame Spooler** (automatic OPFS → IndexedDB → 64 MB RAM fallback), parallel `2–6` `zxing-cpp` WebAssembly decoder workers, blind 3×3 RGB color crosstalk unmixing, pure-JS GF(256) intra/inter-frame RS repair, WebCrypto SHA-256 verification, edge-free full-screen viewfinder with QR alignment coaching, autofocus lock (`AF-L`), raw video recording, and direct verified `.zip` sharing (System Share Sheet, Email, Google Drive).
  - **Python Webcam Client & Video Unpacker**: `light-beam capture` runs decoupled multi-threaded video-stream decoding directly in memory with early stop once the full `LBF2` set passes CRC-32 + RS + SHA-256 verification; `light-beam unpack` also accepts recorded `.mp4`/`.mov`/`.webm`/`.avi` phone videos directly.

---

## Quick Start

### 1. Install

#### Option A — Zero-Python Standalone Desktop App & CLI (Recommended)

No Python, `pip`, or virtual environment required:

- **Direct Download**: Grab the single-file binary for your OS from [GitHub Releases](https://github.com/sbelal/light-beam/releases) (`light-beam-windows-x64.exe`, `light-beam-linux-x64`, or `light-beam-macos-arm64`) and **double-click it** to launch the Desktop App.
- **One-Line Installer (adds `light-beam` to `PATH` + verifies SHA-256)**:

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/sbelal/light-beam/main/scripts/install.ps1 | iex
```

```bash
# macOS (Apple Silicon) / Linux (x64)
curl -fsSL https://raw.githubusercontent.com/sbelal/light-beam/main/scripts/install.sh | sh
```

#### Option B — From Source (Python 3.10+ with `venv`)

Using a virtual environment is recommended so dependencies stay isolated and the `light-beam` CLI is automatically added to your `PATH`:

```bash
python -m venv .venv

# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .\.venv\Scripts\Activate.ps1

# Core CLI + Web Server:
pip install -e .

# Optional: include native Desktop App (pywebview):
pip install -e ".[desktop]"

# Optional: build your own zero-Python --onefile binary locally:
pip install -e ".[packaging]"
python packaging/build_binary.py --smoke-test
```

### 2. Beam a File or Codebase (Machine A)

```bash
# Option A: Launch the native Desktop App (embeds the live server, renders 1080p QR frames
# directly, shows a LAN Pairing QR code, and supports remote playback control from clients)
light-beam app
# Or pre-load a codebase immediately:
light-beam app ./my-project --mode archive --profile dense --autoplay

# Option B: Headless Sender Server (streams Pass 1 immediately while pre-rendering PNGs
# in parallel with C++ zxing-cpp for instant Pass 2+ replay — HTTPS enabled by default)
light-beam serve ./my-project --mode archive --profile dense --port 8765 --interval 0.15 --autoplay
# Tip: lower --interval down to 0.08–0.15s for 30/60fps video capture;
#      pass --http if you explicitly want plain HTTP (e.g. native Android app over LAN).

# Option C: Export standalone <=1080p PNG images + fullscreen HTML viewer
light-beam encode src/app.py -o ./encoded_frames --profile balanced

# Option D: Export a playable optical video file (.mp4 / .avi) directly for any fullscreen player
light-beam encode ./my-project --mode archive --profile dense --video beam.mp4 --fps 8 --loops 2
```

In the Desktop App or at `https://localhost:8765/`, press **`F`** for fullscreen.

### 3. Capture Automatically with Your Phone or Camera

- **Mobile Browser PWA (`/capture`)** *(see [docs/ANDROID_GUIDE.md](docs/ANDROID_GUIDE.md))*: Scan the Desktop App's **LAN Pairing QR** or open `https://<host>:8765/capture` (installable as an offline PWA on Android Chrome and iOS Safari), tap **Start Capture**, and download or share the SHA-256 verified `.zip` automatically at 100%.
- **Python Webcam Client**:
  ```bash
  light-beam capture --camera 0 --zip snapshots.zip --unpack-dir ./restored
  ```

### 4. Unzip Captured Images or Videos Back to Files (Machine B)

```bash
# CLI: accepts snapshot .zip bundles, recorded videos (.mp4/.mov/.webm/.avi), photo folders, or images
light-beam unzip light-beam-snapshots.zip -o ./restored_codebase
# Or directly unpack a 30/60fps phone video recording of the monitor:
light-beam unzip phone_recording.mp4 -o ./restored_codebase

# Or use the Desktop App's "Unpack" tab / drag-and-drop Web Unzipper UI at http://localhost:8765/unpack
light-beam serve --port 8765
```

### 5. Version Check & Complete Uninstall

```bash
# Display the installed release version
light-beam -v
light-beam --version

# Preview everything light-beam would remove (binary, PATH, temp frames/videos)
light-beam uninstall --dry-run

# Purge only temporary cached frames, videos, and unpack jobs
light-beam uninstall --temp-only

# Completely remove light-beam and all temporary files from Windows, Linux, or macOS
light-beam uninstall
```

---

## Density Profiles

| Profile | Grid | QR Version | Module Size (1080p) | QR ECC | Erasure Tolerance | Typical Source Code / Frame |
|---|---|---|---|---|---|---|
| `robust` | 4×2 | v7 | 8 px/mod | Q (25%) | Lose any **2 full tiles**/frame | ~1.5 KB |
| `balanced` *(default)* | 4×2 | v10 | 7 px/mod | M (15%) | Lose any **1 full tile**/frame | ~4–5 KB |
| `dense` | 4×2 | v14 | 5 px/mod | M (15%) | Lose any **1 full tile**/frame | ~8–10 KB |

---

## Repository Structure

```text
light-beam/
├── src/light_beam/          # Python encoder, camera-resilient decoder, batch planner, unpacker, capture client, FastAPI server, Desktop App & CLI
│   └── static/              # Vendored offline zxing-wasm reader, OPFS spool worker, JS GF(256) LBF2/LBR1 decoder core & Web Worker
├── packaging/               # PyInstaller --onefile spec, dual-mode entrypoint, build helper & frozen binary smoke tests
├── scripts/                 # One-line zero-Python installers (install.ps1 for Windows, install.sh for Linux/macOS)
├── .github/workflows/       # CI test matrix and automated multi-OS GitHub Release binary builder
├── docs/                    # User Guide, Mobile Capture Guide, and Protocol Specification
├── tests/                   # Unit, round-trip, smartphone camera simulation, WASM decoder, Desktop App, and live server-client tests
├── pyproject.toml           # Python package metadata, optional extras (`dev`, `desktop`, `packaging`) & CLI entrypoint (`light-beam`)
└── README.md
```

---

## Running Tests

```bash
# Python + offline WASM decoder suite (unit, camera simulation, color multiplexing, live server & Desktop App)
pytest -v
```
