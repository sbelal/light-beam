# Mobile Capture Guide (`/capture` PWA)

`light-beam` includes an installable offline **Mobile PWA (`/capture`)** engineered for Android Chrome and iOS Safari with zero native installation required.

---

## Installing & Opening `/capture`

1. Start the sender on Machine A (self-signed HTTPS is enabled by default so mobile browsers unlock the rear camera over LAN):
   ```bash
   light-beam app ./my-repo
   # or headless:
   light-beam serve ./my-repo --port 8765 --autoplay
   ```
2. Scan the Desktop App's **LAN / Pair** QR code or open `https://<lan-ip>:8765/capture` on your phone and accept the local self-signed certificate.
3. *(Optional)* Tap **Browser Menu → Add to Home Screen / Install App** to install it as a standalone offline PWA. The Service Worker (`light-beam-pwa-v9`) caches the bundled `zxing-wasm` reader, OPFS spool worker, and JS Reed-Solomon decoder core for full Airplane Mode use.

---

## High-Speed Disk-Spooled Capture & Live Decoding

1. Tap the centered **Start Capture** button on the full-screen viewfinder.
2. Aim your phone at the monitor until the border turns **green** (Yellow/Red borders display centered translucent alignment guidance such as *"Place camera closer"* or *"Move camera to the left"*).
3. Frames are handed off via zero-copy `ImageBitmap` to the off-main-thread **OPFS Disk Spooler** (automatic fallback: OPFS Disk → IndexedDB Disk → 64 MB Compressed RAM), while `2–6` parallel `zxing-cpp` WASM workers decode both monochrome (8-tile) and 3-channel RGB color (24-tile) frames and immediately unlink consumed disk files.
4. Once `100%` of the set is reconstructed and verified via WebCrypto **SHA-256**, the viewfinder closes automatically and displays direct export buttons (**Download Verified `.zip`**, **Share**, **Email**, and **Google Drive**).

---

## Advanced Controls (Swipe Up or Tap Gear Icon)

- **Capture Mode**: Switch between **High-Speed Stream (Disk Spool + Live Decode)** and **Record Raw Video** (`.mp4`/`.webm` for offline unpacking on PC via `light-beam unpack`).
- **Camera & Focus**: `Refocus Now`, `Lock Focus (AF-L)`, automatic focus lock once ≥4 QR tiles decode, Lens selector, Manual Focus & Zoom sliders, and Tap-to-Focus directly on the viewfinder.
- **Snapshots & Server Upload**: Optional JPEG snapshot retention, snapshot `.zip` export, and direct `POST /api/unpack` upload.
