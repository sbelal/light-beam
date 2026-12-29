# light-beam Protocol & Architecture Specification

This document describes the binary wire format, optical canvas layout, error correction layers, decoding pipeline, and HTTP/SSE sync API implemented by `light-beam`.

---

## 1. Visual Canvas Layout (≤ 1080p)

Every generated image is strictly bounded to `640×360` … `1920×1080` pixels (`1920×1080` default) on a pure white (`#FFFFFF`) background:

- **4 Concentric Corner Fiducials** (`48×48` px at 1080p, `1:1:2:1:1` black/white/black nested squares): placed at the 4 corners of the frame for perspective homography recovery even if zero QR tiles decode on the first pass.
- **Top Metadata Bar**: displays `LIGHT-BEAM | <file_path>` on the left and `SET <set_idx>/<set_total> | FILE <idx>/<total> | ID <transfer_id> | SHA <prefix>` (or `FRAME <idx> / <total>` for standalone single-file encodes) on the right.
- **Center 4×2 QR Tile Grid** (`8` tiles total): utilizes the 16:9 aspect ratio efficiently with a full 4-module white quiet zone around every QR symbol.
- **Bottom Status Bar**: displays filename, byte size, compression mode (`zlib` / `raw`), profile details, module pixel size, and canvas resolution.

---

## 2. Two-Layer Error Correction & Base45 Encoding

### Per-Tile QR Encoding
Each tile packet is serialized to binary, converted to pure ASCII via **RFC 9285 Base45** (`0-9A-Z $%*+-./:`), and stored in **QR Alphanumeric mode**. Base45 achieves ~97% of raw binary QR capacity while completely avoiding ECI/UTF-8/null-byte transcoding issues across different camera/QR libraries.

### Cross-Tile Reed-Solomon Erasure Coding
Inside every frame, the frame payload block is split evenly across `K` data shards (`S_0 .. S_{K-1}`) and augmented with `P` column-wise **GF(256) Reed-Solomon parity shards** (`S_K .. S_{K+P-1}`):
- `balanced` / `dense`: `K = 7`, `P = 1` — any **7 of 8** tiles reconstruct the complete frame.
- `robust`: `K = 6`, `P = 2` — any **6 of 8** tiles reconstruct the complete frame.

---

## 3. Binary Wire Format

All multi-byte integers are **big-endian** (network byte order).

### Tile Packet (inside each QR symbol, before Base45)

| Offset | Size (bytes) | Field | Description |
|---|---|---|---|
| `0` | `2` | `magic` | ASCII `LB` (`0x4C 0x42`) |
| `2` | `1` | `version` | Protocol version (`1`) |
| `3` | `4` | `transfer_id` | `uint32` session/file identifier |
| `7` | `2` | `frame_index` | `uint16` 0-based frame number (`0 .. total_frames - 1`) |
| `9` | `2` | `total_frames` | `uint16` total images in this file's series (`>= 1`) |
| `11` | `1` | `tile_index` | `uint8` tile slot (`0 .. K + P - 1`) |
| `12` | `1` | `data_tiles` | `uint8` number of data shards (`K`) |
| `13` | `1` | `parity_tiles` | `uint8` number of RS parity shards (`P`) |
| `14` | `2` | `shard_len` | `uint16` byte length of `shard` |
| `16` | `4` | `crc32` | `uint32` IEEE CRC-32 over header bytes `[0..15]` + `shard` |
| `20` | `shard_len` | `shard` | Data or RS parity shard bytes |

### Frame Block (reconstructed from any `>= K` valid tiles of a frame)

Every frame independently repeats full file **and whole-set** metadata (`LBF2`, 79-byte fixed prefix) so any single frame can be inspected standalone, clients joining mid-playback immediately know the exact set size, and inter-frame RS repair frames can reconstruct any missing source frame completely standalone:

| Offset | Size (bytes) | Field | Description |
|---|---|---|---|
| `0` | `4` | `magic` | ASCII `LBF2` |
| `4` | `4` | `transfer_id` | `uint32` embedded file transfer identifier (self-contained for inter-frame repair) |
| `8` | `2` | `frame_index` | `uint16` 0-based per-file frame index |
| `10` | `2` | `total_frames` | `uint16` total frames in this file's series |
| `12` | `8` | `file_size` | `uint64` original uncompressed file size in bytes |
| `20` | `32` | `file_sha256` | Full SHA-256 digest of original uncompressed file |
| `52` | `1` | `compression` | `0 = raw`, `1 = zlib` (level 9, used only when smaller) |
| `53` | `4` | `stream_size` | `uint32` total byte length of the compressed stream |
| `57` | `4` | `chunk_offset` | `uint32` byte offset of this frame's slice in the stream |
| `61` | `2` | `chunk_len` | `uint16` byte length of `chunk_data` |
| `63` | `2` | `name_len` | `uint16` UTF-8 byte length of `file_name` |
| `65` | `2` | `path_len` | `uint16` UTF-8 byte length of `file_path` |
| `67` | `4` | `batch_id` | `uint32` identifier shared by every image in the entire beamed set |
| `71` | `4` | `batch_frame_index` | `uint32` 0-based sequential image index across all source frames (`0 .. batch_total_frames - 1`) |
| `75` | `4` | `batch_total_frames` | `uint32` total number of systematic source images in the entire set (`>= 1`) |
| `79` | `name_len` | `file_name` | UTF-8 filename (e.g., `encoder.py`) |
| `79+name_len` | `path_len` | `file_path` | Normalized POSIX relative path (e.g., `src/light_beam/encoder.py`) |
| `...` | `chunk_len` | `chunk_data` | Slice of compressed file stream |

### Inter-Frame Systematic Repair Block (`LBR1`)

After emitting all $M$ systematic `LBF2` source frames (0% overhead on a clean pass), `light-beam` partitions the $M$ source frames into stripes of up to `stripe_size` frames (default `32`, max `192`) and appends a finite, round-robin interleaved pool of GF(256) Reed-Solomon parity frames (`--repair-ratio`, default `0.25` = +25% parity). Any dropped source frames in a stripe (up to $P$ erasures) are recovered immediately when the repair tail arrives, without waiting for another full playback loop:

| Offset | Size (bytes) | Field | Description |
|---|---|---|---|
| `0` | `4` | `magic` | ASCII `LBR1` |
| `4` | `4` | `batch_id` | `uint32` shared set identifier |
| `8` | `4` | `batch_total_source` | `uint32` total systematic source frames $M$ in the set |
| `12` | `2` | `stripe_id` | `uint16` 0-based stripe index |
| `14` | `4` | `stripe_start` | `uint32` first global source frame index covered by this stripe |
| `18` | `2` | `stripe_data_count` | `uint16` $K$: number of source frames in this stripe |
| `20` | `2` | `stripe_parity_count` | `uint16` $P$: number of repair frames in this stripe |
| `22` | `2` | `repair_index` | `uint16` 0-based parity slot (`0 .. P - 1`, RS shard index `K + repair_index`) |
| `24` | `2` | `payload_len` | `uint16` uniform byte length of the stripe's RS parity payload |
| `26` | `2` | `flags` | `uint16` reserved (`0`) |
| `28` | `payload_len` | `payload` | GF(256) Reed-Solomon inter-frame parity payload |

### Archive Codebase Bundles
When beaming a directory with `--mode archive`, files are packed into a deterministic `gzip`-compressed tar archive named `<name>.lightbeam.tar.gz`. During `unpack`, any recovered file ending with `.lightbeam.tar.gz` is automatically extracted with strict path-traversal protection inside `output_dir`.

---

## 4. Multi-Pass Camera Photo Decoding Pipeline

For each input photo, `scan_image()` runs an escalating cascade and stops as soon as `>= K` valid tiles are recovered:

1. **EXIF Normalization**: Applies `PIL.ImageOps.exif_transpose` so sideways/portrait phone shots are upright.
2. **Pass 1 (Fast Direct Scan)**: `zxing-cpp` multi-QR scan with `LocalAverage` binarizer (~50–150 ms on clean photos).
3. **Pass 2 (De-Moiré & Illumination Normalization)**:
   - Gaussian de-moiré blur (`sigma=1.1`) + CLAHE contrast equalization + `try_denoise=True`.
   - Stronger blur (`sigma=1.5`) + `GlobalHistogram` binarizer for directional glare gradients.
   - Area-resampling downscale to ~1920px wide for high-MP phone photos to suppress LCD RGB subpixel moiré.
4. **Pass 3 (Perspective Dewarping + Per-Tile ROI Decoding)**:
   - **3A (QR-Anchored Homography)**: If ≥2 QR tiles decoded in Pass 1/2, uses their 8+ detected corner points to warp the monitor flat to canonical `1920×1080`.
   - **3B (Fiducial Homography)**: Locates nested concentric squares (`RETR_TREE`), extracts the 4 convex-hull corner fiducials, and warps the monitor flat to `1920×1080`.
   - Crops each missing tile with padding and applies a 6-filter cascade (raw, Gaussian+CLAHE, GlobalHistogram, adaptive Gaussian thresholds, unsharp mask, 0.65× area downscale).
5. **Cross-Photo Merging & Verification**: `DecoderSession` merges decoded tiles from all supplied photos/ZIPs by `(transfer_id, frame_index)`, runs RS erasure recovery, reassembles the stream, decompresses, checks SHA-256, and writes sanitized paths strictly inside `output_dir`.

---

## 5. Sender, Studio & Unpacker HTTP/SSE API

| Method & Route | Description |
|---|---|
| `GET /` | Unified Desktop & Web Studio (`render_studio_html()`) or Fullscreen 1080p Sender Monitor Display |
| `GET /capture` | Installable Mobile PWA Camera Capture Client with offline WASM live QR/RS decoding |
| `GET /wasm/{asset_name}` | Offline bundled `zxing_reader.wasm`, `zxing_reader.js`, `decoder_core.js`, and `wasm_worker.js` |
| `GET /unpack` | Drag-and-drop Image / Recorded Video / Snapshot-ZIP Unzipper UI |
| `GET /api/network-info` | Active server LAN URLs, scheme, port, Desktop App flag, and active session status |
| `GET /api/pairing-qr.png` | Dynamically generated PNG QR code encoding the preferred LAN pairing URL for mobile clients |
| `POST /api/beam/load` | Dynamically build and load a new `BeamPlan` (JSON: `paths`, `mode`, `profile`, `interval_ms`, `repair_ratio`, `stripe_size`, `respect_gitignore`, `autoplay`, etc.) and start parallel PNG pre-rendering |
| `POST /api/beam/unload` | Unload the active beam session and clean up its temporary pre-render directory |
| `POST /api/beam/export-video` | Export the active beam session to a playable optical video file (`.mp4` / `.avi`) on disk |
| `GET /api/manifest` | JSON manifest of beamed files, global frames, profile, render status, and playback state |
| `GET /api/render-status` | Parallel temp-store pre-render progress (`rendered`, `total`, `ready`, `prerendering`) |
| `GET /api/state` | Current playback state (`current_index`, `playing`, `interval_ms` >= 50 ms, `loop`, `revision`) |
| `GET /api/events` | Server-Sent Events (SSE) stream pushing synced playback overrides and session reloads to the monitor display |
| `POST /api/control` | Control sender (`action`: `next`, `prev`, `jump`, `play`, `pause`, `set_interval`, `set_loop`) |
| `GET /api/frame/{index}.png` | Pre-rendered temp-store ≤1080p PNG for global frame `index` (falls back to threaded render) |
| `POST /api/unpack` | Multipart upload of photos, recorded videos (`.mp4`/`.webm`/`.mov`/`.avi`), or snapshot `.zip` files |
| `GET /api/unpack/{job_id}/download.zip` | Download all restored files for a completed unpack job as a `.zip` |
| `GET /api/unpack/{job_id}/file?path=...` | Download a single restored file from an unpack job |
