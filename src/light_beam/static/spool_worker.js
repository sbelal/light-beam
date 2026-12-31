/* Off-main-thread Disk-Backed Compressed Frame Spooler for light-beam.
 *
 * Receives zero-copy ImageBitmap frames from the camera producer loop (<1ms on main thread),
 * checks motion/change on a 160x90 thumbnail, encodes crisp changing frames to compressed
 * JPEG (~150KB vs 8.3MB raw RGBA = ~55x smaller), and spools them to disk so 20-30fps
 * playback can be captured with zero dropped frames and near-zero RAM usage.
 *
 * Storage tiers (automatic selection):
 *   1. OPFS (Origin Private File System, disk) via createSyncAccessHandle (Chrome + Safari)
 *      or createWritable (Chrome/Edge/Firefox) — multi-GB quota, ~0 MB RAM.
 *   2. IndexedDB (disk) — universal browser fallback.
 *   3. Bounded Compressed RAM Queue (64 MB cap ≈ 400 compressed JPEGs) — incognito fallback.
 */
"use strict";

const SPOOL_DIR_NAME = "lightbeam_spool";
const IDB_NAME = "lightbeam_spool_db";
const IDB_STORE = "frames";
const MAX_GRAB_DIM = 1920;
const MAX_RAM_BYTES = 64 * 1024 * 1024; // 64 MB compressed cap if disk storage blocked

let storageTier = "ram"; // "opfs" | "idb" | "ram"
let opfsDir = null;
let idbDb = null;

// Reused offscreen canvases inside worker (zero GPU/GC churn)
const analysisCanvas = (typeof OffscreenCanvas !== "undefined") ? new OffscreenCanvas(160, 90) : null;
const analysisCtx = analysisCanvas ? analysisCanvas.getContext("2d", { willReadFrequently: true }) : null;

let encodeCanvas = null;
let encodeCtx = null;

let nextSeq = 0;
let lastGray = null;
let lastSpooledMs = 0;
let ramBytesHeld = 0;

function sampleGrayFromBitmap(bitmap) {
  if (!analysisCtx) return null;
  analysisCtx.drawImage(bitmap, 0, 0, 160, 90);
  const img = analysisCtx.getImageData(0, 0, 160, 90).data;
  const g = new Uint8Array(160 * 90);
  for (let i = 0, j = 0; i < img.length; i += 4, j++) {
    g[j] = (img[i] * 77 + img[i + 1] * 150 + img[i + 2] * 29) >> 8;
  }
  return g;
}

function meanAbsDiff(a, b) {
  let sum = 0;
  for (let i = 0; i < a.length; i++) sum += Math.abs(a[i] - b[i]);
  return sum / a.length;
}

function hasQrVisualSignature(gray) {
  const hist = new Uint16Array(256);
  let strongEdges = 0;
  const W = 160, H = 90;
  for (let y = 0; y < H; y++) {
    const row = y * W;
    for (let x = 0; x < W; x++) {
      const v = gray[row + x];
      hist[v]++;
      if (x > 0 && Math.abs(v - gray[row + x - 1]) >= 40) strongEdges++;
      if (y > 0 && Math.abs(v - gray[row - W + x]) >= 40) strongEdges++;
    }
  }
  const total = W * H;
  let acc = 0, p05 = 0, p95 = 255;
  for (let i = 0; i < 256; i++) {
    acc += hist[i];
    if (acc >= total * 0.05) { p05 = i; break; }
  }
  acc = 0;
  for (let i = 255; i >= 0; i--) {
    acc += hist[i];
    if (acc >= total * 0.05) { p95 = i; break; }
  }
  return (p95 - p05) >= 65 && (strongEdges / (2 * total)) >= 0.03;
}

function openIdb() {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      reject(new Error("IndexedDB unavailable"));
      return;
    }
    const req = indexedDB.open(IDB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(IDB_STORE)) {
        db.createObjectStore(IDB_STORE);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error("IndexedDB open failed"));
  });
}

function idbPut(key, blob) {
  return new Promise((resolve, reject) => {
    if (!idbDb) { reject(new Error("IDB closed")); return; }
    const tx = idbDb.transaction(IDB_STORE, "readwrite");
    tx.objectStore(IDB_STORE).put(blob, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

function idbClearAll() {
  return new Promise((resolve) => {
    if (!idbDb) { resolve(); return; }
    try {
      const tx = idbDb.transaction(IDB_STORE, "readwrite");
      tx.objectStore(IDB_STORE).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    } catch (_) {
      resolve();
    }
  });
}

async function writeOpfsFile(filename, arrayBuffer) {
  const fh = await opfsDir.getFileHandle(filename, { create: true });
  // Prefer createSyncAccessHandle inside Web Workers (works on BOTH Safari 15.2+ and Chrome!).
  // Intentionally omit per-frame access.flush() fsync so burst writes run at page-cache speed (<1ms).
  if (typeof fh.createSyncAccessHandle === "function") {
    const access = await fh.createSyncAccessHandle();
    try {
      access.truncate(0);
      access.write(new Uint8Array(arrayBuffer), { at: 0 });
    } finally {
      access.close();
    }
    return;
  }
  if (typeof fh.createWritable === "function") {
    const writable = await fh.createWritable();
    await writable.write(arrayBuffer);
    await writable.close();
    return;
  }
  throw new Error("OPFS handle supports neither createSyncAccessHandle nor createWritable");
}

async function clearOpfsSpool() {
  if (!opfsDir) return;
  // Delete individual files without removing the directory itself, so decoder workers'
  // cached DirectoryHandles never become stale (NotFoundError) across sessions/resets.
  try {
    const names = [];
    for await (const [name] of opfsDir.entries()) {
      names.push(name);
    }
    for (const name of names) {
      await opfsDir.removeEntry(name).catch(() => {});
    }
  } catch (_) {}
}

async function initStorage() {
  if (typeof OffscreenCanvas === "undefined") {
    self.postMessage({ type: "error", error: "OffscreenCanvas unavailable in worker" });
    return;
  }

  // Tier 1: OPFS Disk Storage (Chrome, Edge, Firefox, iOS Safari 15.2+)
  if (self.navigator && self.navigator.storage && typeof self.navigator.storage.getDirectory === "function") {
    try {
      const root = await self.navigator.storage.getDirectory();
      opfsDir = await root.getDirectoryHandle(SPOOL_DIR_NAME, { create: true });
      // Smoke-test write + delete to verify actual write permission (fails cleanly in restricted modes)
      await writeOpfsFile("_probe.tmp", new Uint8Array([1, 2, 3, 4]).buffer);
      await opfsDir.removeEntry("_probe.tmp").catch(() => {});
      await clearOpfsSpool();
      storageTier = "opfs";
      self.postMessage({ type: "ready", storageTier });
      return;
    } catch (_) {
      opfsDir = null;
    }
  }

  // Tier 2: IndexedDB Disk Storage
  try {
    idbDb = await openIdb();
    await idbClearAll();
    storageTier = "idb";
    self.postMessage({ type: "ready", storageTier });
    return;
  } catch (_) {
    idbDb = null;
  }

  // Tier 3: Bounded Compressed RAM Fallback
  storageTier = "ram";
  self.postMessage({ type: "ready", storageTier });
}

async function encodeAndSpoolBitmap(bitmap, forceCapture, precheckedContrast) {
  let replied = false;
  try {
    const now = performance.now();
    let hasContrast = precheckedContrast === true;

    if (!forceCapture) {
      const gray = sampleGrayFromBitmap(bitmap);
      const diff = (gray && lastGray) ? meanAbsDiff(gray, lastGray) : 255;

      // Deduplicate identical stationary frames; capture every changing slide at up to 30fps!
      if (lastGray !== null && diff < 1.6 && (now - lastSpooledMs) < 95) {
        replied = true;
        self.postMessage({ type: "skipped" });
        return;
      }

      hasContrast = gray ? hasQrVisualSignature(gray) : true;
      if (!hasContrast) {
        replied = true;
        self.postMessage({ type: "no_qr" });
        return;
      }
      lastGray = gray;
      lastSpooledMs = now;
    } else {
      lastSpooledMs = now;
    }

    // Cap dimensions at 1920px max to avoid 4K bloat while keeping crisp QR modules
    let gw = bitmap.width;
    let gh = bitmap.height;
    const maxDim = Math.max(gw, gh);
    if (maxDim > MAX_GRAB_DIM) {
      const scale = MAX_GRAB_DIM / maxDim;
      gw = Math.round(gw * scale);
      gh = Math.round(gh * scale);
    }
    if (!encodeCanvas || encodeCanvas.width !== gw || encodeCanvas.height !== gh) {
      encodeCanvas = new OffscreenCanvas(gw, gh);
      encodeCtx = encodeCanvas.getContext("2d", { alpha: false });
    }
    encodeCtx.drawImage(bitmap, 0, 0, gw, gh);

    // High-quality JPEG (0.94) preserves crisp high-density QR edges & RGB chroma channels
    const blob = await encodeCanvas.convertToBlob({ type: "image/jpeg", quality: 0.94 });
    const seq = ++nextSeq;
    const filename = `f_${String(seq).padStart(6, "0")}.jpg`;
    const size = blob.size;

    if (storageTier === "opfs" && opfsDir) {
      try {
        const ab = await blob.arrayBuffer();
        await writeOpfsFile(filename, ab);
        replied = true;
        self.postMessage({
          type: "spooled",
          id: seq,
          storageTier: "opfs",
          opfsFile: filename,
          width: gw,
          height: gh,
          bytes: size,
          hasContrast,
        });
        return;
      } catch (_) {
        // Fall through to RAM blob delivery if disk fills up unexpectedly
      }
    }

    if (storageTier === "idb" && idbDb) {
      try {
        await idbPut(filename, blob);
        replied = true;
        self.postMessage({
          type: "spooled",
          id: seq,
          storageTier: "idb",
          idbKey: filename,
          width: gw,
          height: gh,
          bytes: size,
          hasContrast,
        });
        return;
      } catch (_) {}
    }

    // Bounded compressed RAM fallback (64 MB cap)
    if (ramBytesHeld + size > MAX_RAM_BYTES) {
      replied = true;
      self.postMessage({ type: "dropped_ram_cap", id: seq });
      return;
    }
    ramBytesHeld += size;
    replied = true;
    self.postMessage({
      type: "spooled",
      id: seq,
      storageTier: "ram",
      blob,
      width: gw,
      height: gh,
      bytes: size,
      hasContrast,
    });
  } catch (_) {
    if (!replied) {
      replied = true;
      self.postMessage({ type: "skipped" });
    }
  } finally {
    if (!replied) {
      self.postMessage({ type: "skipped" });
    }
    try { bitmap.close(); } catch (_) {}
  }
}

// Serialize bitmap ingestion cleanly so OPFS writes stay strictly ordered without races
let workChain = Promise.resolve();

self.onmessage = (ev) => {
  const msg = ev.data;
  if (!msg) return;
  if (msg.type === "init") {
    workChain = workChain.then(() => initStorage());
    return;
  }
  if (msg.type === "frame" && msg.bitmap) {
    workChain = workChain.then(() => encodeAndSpoolBitmap(msg.bitmap, !!msg.force, msg.hasContrast));
    return;
  }
  if (msg.type === "release_ram") {
    ramBytesHeld = Math.max(0, ramBytesHeld - (msg.bytes || 0));
    return;
  }
  if (msg.type === "clear") {
    workChain = workChain.then(async () => {
      lastGray = null;
      lastSpooledMs = 0;
      ramBytesHeld = 0;
      await clearOpfsSpool();
      await idbClearAll();
      self.postMessage({ type: "cleared" });
    });
  }
};
