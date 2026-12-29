# Mobile & Native Android App Guide

`light-beam` provides two phone capture clients so you can photograph 1080p frames off a laptop or desktop monitor automatically:

1. **Native Android App (`android/`)** *(Recommended for Android)* — Kotlin + CameraX, full hardware sensor resolution, tap-to-focus, works in Airplane Mode and over plain LAN HTTP without browser HTTPS warnings.
2. **Installable Mobile PWA / Standalone HTML (`/capture`)** — Works on both Android and iOS browsers with zero native build step.

---

## Option 1: Native Android App (`android/`)

### Features
- **High-Throughput CameraX 1080p `ImageAnalysis` Video-Stream Capture** — captures settled frames directly from the live video stream with zero still-shutter lag (supporting 5–10+ fps optical beaming).
- **Tap-to-Focus**: Tap anywhere on the laptop monitor inside the viewfinder to lock autofocus and metering.
- **Screen-Awake Lock**: Prevents the phone display from sleeping during long multi-file codebase transfers.
- **Air-Gap Auto-Watch** *(works in Airplane Mode)*: Uses CameraX `ImageAnalysis` on the raw YUV luma (`Y`) plane (`160×90` grid, zero bitmap allocations) to detect monitor slide changes, wait for stability, and snap automatically with a green border flash and haptic tick.
- **Synced Server Beam**: Connects to `light-beam app` (Desktop App) or `light-beam serve` over plain LAN HTTP (`http://<sender-ip>:8765`), fetches `/api/manifest`, pauses the sender timer, and steps frame `1 → N` automatically.
- **Instant ZIP Export & Android Share Sheet**: Packages all JPEGs into a Store-mode `light-beam-snapshots-YYYYMMDD_HHmmss.zip` (zero CPU waste recompressing JPEGs), saves a copy to `Downloads`, and opens Android's Share Sheet (Quick Share / Nearby Share / USB / Drive / etc.).
- **Direct Upload & Unzip**: Optionally POSTs the captured snapshot ZIP straight to Machine B's `light-beam app` or `light-beam web` `/api/unpack` endpoint.

### Building the APK

Requirements:
- **JDK 17 or 21**
- **Android SDK** (`ANDROID_HOME` with Platform API 34)
- **Gradle 8.8+** (or open the `android/` folder directly in **Android Studio**)

```bash
cd android
gradle testDebugUnitTest assembleDebug
```

The compiled debug APK is written to:

```text
android/app/build/outputs/apk/debug/app-debug.apk
```

### Installing on an Android Phone

**Via USB (`adb`)**:
1. Enable **Developer Options → USB Debugging** on your Android phone and connect via USB.
2. Run:
   ```bash
   adb install -r android/app/build/outputs/apk/debug/app-debug.apk
   ```

**Via APK sideload**:
- Copy `app-debug.apk` to your phone and open it from your Files app (allow "Install unknown apps" when prompted).

### Using the Android App

1. Open **light-beam** and grant Camera permission.
2. Prop your phone steady facing Machine A's monitor so all 4 corner fiducial squares fit inside the frame.
3. **Tap the monitor** inside the viewfinder to focus sharply.
4. Pick a capture mode:
   - **Air-Gap Auto-Watch** *(no network needed)*:
     - Start `light-beam app ./my-repo --autoplay --interval 0.2` (or `light-beam serve ./my-repo --autoplay --interval 0.2`) on Machine A and press **`F`** for fullscreen.
     - Tap **Start Auto Capture** on the phone. Watch the snapshot counter climb automatically as each slide settles.
     - Tap **Stop** once the series completes a full pass (with inter-frame `LBR1` repair frames, a few skipped slides are recovered automatically).
   - **Synced Server Beam** *(coordinated over LAN)*:
     - Start `light-beam app ./my-repo` or `light-beam serve ./my-repo --port 8765` on Machine A and press **`F`** for fullscreen.
     - Select **Synced Server Beam**, enter `http://<machine-a-ip>:8765` (shown in the Desktop App's **LAN / Pair** panel), adjust settle delay if needed (`450` ms default), and tap **Start Auto Capture**.
     - The app steps the monitor through every frame `1 → N` and stops automatically when done.
   - **Manual Snap**: Tap **Snap** anytime to capture an individual frame manually.
5. Export your snapshots:
   - Tap **Share ZIP** to save `light-beam-snapshots-*.zip` to `Downloads` and share it to Machine B (then run `light-beam unzip light-beam-snapshots-*.zip -o ./restored` on Machine B).
   - Or enter Machine B's `light-beam app` / `light-beam web` URL (e.g. `http://<machine-b-ip>:8765`) and tap **Upload & Unzip**.

---

## Option 2: Installable Mobile PWA (`/capture`) with Offline WASM Live Decoding

Works on both Android Chrome and iOS Safari with no APK build required:

1. Start the sender with `--https` (browsers require HTTPS to unlock the rear camera over a LAN IP):
   ```bash
   light-beam app ./my-repo --https
   # or headless:
   light-beam serve ./my-repo --https --port 8765
   # or on Machine B:
   light-beam web --https --port 8765
   ```
2. Scan the Desktop App's **LAN / Pair** QR code or open `https://<lan-ip>:8765/capture` on your phone and accept the local self-signed certificate.
3. Optional: Tap **Browser Menu → Add to Home Screen / Install App** to install it as a standalone offline PWA (its Service Worker caches the bundled `zxing-wasm` reader and JS decoder core for Airplane Mode use).
4. Tap **Start Camera**, choose **Air-Gap Auto-Watch** or **Synced Auto-Beam**, and tap **Start Automated Capture**:
   - With **Live WASM Decode** enabled, your phone decodes `LBF2` source frames and `LBR1` inter-frame RS repair frames directly on-device, verifies SHA-256 via WebCrypto, stops automatically at 100%, and lets you download the restored files directly as a `.zip`.
   - You can also download the raw `light-beam-snapshots.zip` bundle for offline unpacking on Machine B.

## Option 3: Standalone Offline HTML Export

Generate a single self-contained HTML file with zero external dependencies:

```bash
light-beam export-mobile-app -o light_beam_capture.html
```

You can host this single HTML file on any static HTTPS server (or local dev server) for mobile browser capture.
