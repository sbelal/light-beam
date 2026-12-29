# light-beam

**Transfer files and entire codebases by light.**

`light-beam` converts single files (such as Python scripts or binaries) or entire project repositories into **≤ 1080p** camera-scannable images engineered for monitor-to-phone photography, pairs with automated camera capture clients (**Native Android CameraX app**, **installable Mobile PWA / HTML app with offline WASM live decoding**, and **Python webcam client**), and unzips captured photo bundles or recorded videos back into the exact original directory tree with **SHA-256** verification.

Runs as a **zero-Python single-file Desktop App & CLI** on Windows, Linux, and macOS — or from source via Python 3.10+.

```text
Machine A (Sender)                    Phone / Camera Client                      Machine B (Receiver)
──────────────────                    ─────────────────────                      ────────────────────
light-beam Desktop App (double-click) Native Android App (android/)        ──►   light-beam unzip snapshots.zip -o ./out
OR light-beam serve ./my-repo   ──►   OR Mobile PWA (/capture + WASM live)       OR light-beam unzip recording.mp4 -o ./out
Embeds live server + 1080p QR canvas  OR Python Webcam (light-beam capture)      OR Desktop / Web Unzipper UI (/unpack)
(auto-paced or client-synced + QR)    Auto-snaps or live-decodes to .zip         Parallel decode + RS recovery + SHA-256
```

## Documentation & User Guides

- **[User Guide](docs/USER_GUIDE.md)** — Complete walkthrough for zero-Python installation, the native Desktop App (`light-beam app`), single-file transfer, air-gap & synced codebase beaming, video export/unpack, photography best practices, CLI reference, Python API, and troubleshooting.
- **[Android & Mobile Capture Guide](docs/ANDROID_GUIDE.md)** — Building, installing, and using the native Kotlin CameraX Android app (`android/`), installable mobile PWA (`/capture`), and standalone HTML export.
- **[Protocol & Architecture Spec](docs/PROTOCOL.md)** — Wire format (`LBF2` / `LBR1`), RFC 9285 Base45 QR Alphanumeric encoding, intra-frame & inter-frame Reed-Solomon erasure coding, 1080p canvas layout, multi-pass camera decoder, and HTTP/SSE/Studio API.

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
  - **Native Android App (`android/`)**: Kotlin + CameraX 1080p `ImageAnalysis` video-stream frame capture (zero still-shutter lag, works in Airplane Mode!), tap-to-focus, zero-copy Y-plane `StabilityDetector`, Synced Server Beam over plain LAN HTTP, Store-mode ZIP saved to `Downloads` + Share Sheet, and direct upload to `/api/unpack`.
  - **Mobile PWA / Standalone HTML**: Installable offline `/capture` web app with 60 Hz `requestAnimationFrame` video-stream capture AND **offline on-device WASM live decoding** (bundled `zxing-cpp` WebAssembly worker + pure-JS GF(256) intra/inter-frame RS repair + WebCrypto SHA-256 verification + automatic early stop & direct restored ZIP download), plus `light-beam export-mobile-app`.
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

# Option B: Headless Sender Server (pre-renders PNGs in parallel to a temp store
# and swaps frames client-side on monitor vsync — default 0.2s / 5 fps)
light-beam serve ./my-project --mode archive --profile dense --port 8765 --interval 0.15 --autoplay
# Tip: lower --interval down to 0.08–0.15s for 30/60fps video capture;
#      add --https if using a mobile browser over LAN Wi-Fi.

# Option C: Export standalone <=1080p PNG images + fullscreen HTML viewer
light-beam encode src/app.py -o ./encoded_frames --profile balanced

# Option D: Export a playable optical video file (.mp4 / .avi) directly for any fullscreen player
light-beam encode ./my-project --mode archive --profile dense --video beam.mp4 --fps 8 --loops 2
```

In the Desktop App or at `http://localhost:8765/`, press **`F`** for fullscreen.

### 3. Capture Automatically with Your Phone or Camera

- **Native Android App** *(see [docs/ANDROID_GUIDE.md](docs/ANDROID_GUIDE.md))*:
  ```bash
  cd android
  gradle testDebugUnitTest assembleDebug
  adb install -r app/build/outputs/apk/debug/app-debug.apk
  ```
- **Mobile Browser PWA**: Scan the Desktop App's **LAN Pairing QR** or open `https://<host>:8765/capture` (or export offline via `light-beam export-mobile-app -o light_beam_capture.html`), choose **Air-Gap Auto-Watch** or **Synced Auto-Beam**, and download the live-decoded files or `light-beam-snapshots.zip`.
- **Python Webcam Client**:
  ```bash
  light-beam capture --server http://<sender-ip>:8765 --zip snapshots.zip
  # Or pure air-gap (zero network to Machine A):
  light-beam capture --camera 0 --zip snapshots.zip --unpack-dir ./restored
  ```

### 4. Unzip Captured Images or Videos Back to Files (Machine B)

```bash
# CLI: accepts snapshot .zip bundles, recorded videos (.mp4/.mov/.webm/.avi), photo folders, or images
light-beam unzip light-beam-snapshots.zip -o ./restored_codebase
# Or directly unpack a 30/60fps phone video recording of the monitor:
light-beam unzip phone_recording.mp4 -o ./restored_codebase

# Or use the Desktop App's "Unpack" tab / drag-and-drop Web Unzipper UI at http://localhost:8765/unpack
light-beam web --port 8765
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
│   └── static/              # Vendored offline zxing-wasm reader, JS GF(256) LBF2/LBR1 decoder core & Web Worker
├── android/                 # Native Kotlin + CameraX Android capture app & JVM unit tests
├── packaging/               # PyInstaller --onefile spec, dual-mode entrypoint, build helper & frozen binary smoke tests
├── scripts/                 # One-line zero-Python installers (install.ps1 for Windows, install.sh for Linux/macOS)
├── .github/workflows/       # CI test matrix and automated multi-OS GitHub Release binary builder
├── docs/                    # User Guide, Android Guide, and Protocol Specification
├── tests/                   # Unit, round-trip, smartphone camera simulation, WASM decoder, Desktop App, and live server-client tests
├── pyproject.toml           # Python package metadata, optional extras (`dev`, `desktop`, `packaging`) & CLI entrypoint (`light-beam`)
└── README.md
```

---

## Running Tests

```bash
# Python + offline WASM decoder suite (unit, camera simulation, live server + synced client + Desktop App)
pytest -v

# Android Kotlin unit tests & debug APK build
cd android && gradle testDebugUnitTest assembleDebug
```
