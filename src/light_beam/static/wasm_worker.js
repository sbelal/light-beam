/* Off-main-thread Web Worker running offline ZXing-C++ WASM QR decoding for light-beam.
 *
 * Automatically detects both monochrome (8-tile) and 3-channel RGB color-multiplexed
 * (24-tile) light-beam frames:
 *   - Monochrome frames run a single ultra-fast native pass (~12ms, maxNumberOfSymbols=8).
 *   - Color frames run blind 3x3 crosstalk/AWB unmixing in-worker (<4ms) and decode
 *     R, G, B channels cleanly into up to 24 independent QR tiles.
 */
"use strict";

const SPOOL_DIR_NAME = "lightbeam_spool";
const IDB_NAME = "lightbeam_spool_db";
const IDB_STORE = "frames";

let zxingReady = false;
let initError = null;
let workerOpfsDir = null;
let workerIdbDb = null;
let decodeCanvas = null;
let decodeCtx = null;

// Reusable offscreen RGBA channel buffers (zero per-frame GC churn for color frames)
let chBufSize = 0;
let chBufR = null;
let chBufG = null;
let chBufB = null;

async function getWorkerOpfsDir() {
  if (workerOpfsDir) return workerOpfsDir;
  const root = await navigator.storage.getDirectory();
  workerOpfsDir = await root.getDirectoryHandle(SPOOL_DIR_NAME, { create: true });
  return workerOpfsDir;
}

function getWorkerIdb() {
  if (workerIdbDb) return Promise.resolve(workerIdbDb);
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(IDB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(IDB_STORE)) db.createObjectStore(IDB_STORE);
    };
    req.onsuccess = () => { workerIdbDb = req.result; resolve(workerIdbDb); };
    req.onerror = () => reject(req.error);
  });
}

function readAndDeleteIdbBlob(key) {
  return getWorkerIdb().then((db) => new Promise((resolve, reject) => {
    const tx = db.transaction(IDB_STORE, "readwrite");
    const store = tx.objectStore(IDB_STORE);
    const getReq = store.get(key);
    let blob = null;
    getReq.onsuccess = () => {
      blob = getReq.result || null;
      store.delete(key);
    };
    tx.oncomplete = () => resolve(blob);
    tx.onerror = () => reject(tx.error);
  }));
}

async function readAndDeleteOpfsBlob(filename) {
  let dir = await getWorkerOpfsDir();
  let fh;
  try {
    fh = await dir.getFileHandle(filename);
  } catch (err) {
    // Refresh cached directory handle once in case the directory was recreated
    workerOpfsDir = null;
    dir = await getWorkerOpfsDir();
    fh = await dir.getFileHandle(filename);
  }
  let blob = null;
  if (typeof fh.getFile === "function") {
    const file = await fh.getFile();
    const bytes = await file.arrayBuffer();
    blob = new Blob([bytes], { type: "image/jpeg" });
  } else if (typeof fh.createSyncAccessHandle === "function") {
    const access = await fh.createSyncAccessHandle();
    try {
      const sz = access.getSize();
      const buf = new Uint8Array(sz);
      access.read(buf, { at: 0 });
      blob = new Blob([buf], { type: "image/jpeg" });
    } finally {
      access.close();
    }
  }
  await dir.removeEntry(filename).catch(() => {});
  return blob;
}

const MAX_GRAB_DIM = 1920;

async function decodeBitmapToRgba(bitmap) {
  try {
    let w = bitmap.width;
    let h = bitmap.height;
    const maxDim = Math.max(w, h);
    if (maxDim > MAX_GRAB_DIM) {
      const scale = MAX_GRAB_DIM / maxDim;
      w = Math.round(w * scale);
      h = Math.round(h * scale);
    }
    if (!decodeCanvas || decodeCanvas.width !== w || decodeCanvas.height !== h) {
      decodeCanvas = new OffscreenCanvas(w, h);
      decodeCtx = decodeCanvas.getContext("2d", { willReadFrequently: true });
    }
    decodeCtx.drawImage(bitmap, 0, 0, w, h);
    const imgData = decodeCtx.getImageData(0, 0, w, h);
    return { clamped: imgData.data, width: w, height: h };
  } finally {
    try { bitmap.close(); } catch (_) {}
  }
}

async function decodeBlobToRgba(blob) {
  const bitmap = await createImageBitmap(blob);
  return decodeBitmapToRgba(bitmap);
}

async function initZxing(wasmUrl) {
  try {
    importScripts("/wasm/zxing_reader.js");
    if (typeof ZXingWASM === "undefined") {
      throw new Error("ZXingWASM global missing after loading zxing_reader.js");
    }
    await ZXingWASM.prepareZXingModule({
      overrides: {
        locateFile: (path) => (path.endsWith(".wasm") ? wasmUrl : `/wasm/${path}`),
      },
      fireImmediately: true,
    });
    zxingReady = true;
    self.postMessage({ type: "ready", engine: "zxing-wasm", protocol: 2 });
  } catch (err) {
    initError = String(err && err.message ? err.message : err);
    self.postMessage({ type: "error", error: initError });
  }
}

function extractBox(pos) {
  if (!pos || !pos.topLeft || !pos.topRight || !pos.bottomRight || !pos.bottomLeft) {
    return null;
  }
  const xs = [pos.topLeft.x, pos.topRight.x, pos.bottomRight.x, pos.bottomLeft.x];
  const ys = [pos.topLeft.y, pos.topRight.y, pos.bottomRight.y, pos.bottomLeft.y];
  const minX = Math.min(xs[0], xs[1], xs[2], xs[3]);
  const maxX = Math.max(xs[0], xs[1], xs[2], xs[3]);
  const minY = Math.min(ys[0], ys[1], ys[2], ys[3]);
  const maxY = Math.max(ys[0], ys[1], ys[2], ys[3]);
  return { minX, minY, maxX, maxY, w: maxX - minX, h: maxY - minY };
}

function detectColorQrFrame(rgba, width, height) {
  const totalPx = width * height;
  const step = Math.max(4, Math.floor(totalPx / 6000));
  let sampled = 0;
  let vivid = 0;
  let rDomCnt = 0;
  let gDomCnt = 0;
  let bDomCnt = 0;
  for (let p = 0; p < totalPx; p += step) {
    const o = p * 4;
    const r = rgba[o], g = rgba[o + 1], b = rgba[o + 2];
    const mx = r > g ? (r > b ? r : b) : (g > b ? g : b);
    const mn = r < g ? (r < b ? r : b) : (g < b ? g : b);
    if ((mx - mn) >= 60) {
      vivid++;
      if (r - (g > b ? g : b) >= 45) rDomCnt++;
      if (g - (r > b ? r : b) >= 45) gDomCnt++;
      if (b - (r > g ? r : g) >= 45) bDomCnt++;
    }
    sampled++;
  }
  if (sampled <= 0 || (vivid / sampled) < 0.08) return false;
  // Require all 3 vivid primaries so wooden desks, warm lamps, or colorful walls
  // around a monochrome monitor never falsely trigger expensive 3-channel unmixing!
  const minPrimary = Math.max(6, sampled * 0.008);
  return rDomCnt >= minPrimary && gDomCnt >= minPrimary && bDomCnt >= minPrimary;
}

function invert3x3(m) {
  const a = m[0], b = m[1], c = m[2];
  const d = m[3], e = m[4], f = m[5];
  const g = m[6], h = m[7], i = m[8];
  const A = e * i - f * h;
  const B = -(d * i - f * g);
  const C = d * h - e * g;
  const D = -(b * i - c * h);
  const E = a * i - c * g;
  const F = -(a * h - b * g);
  const G = b * f - c * e;
  const H = -(a * f - c * d);
  const I = a * e - b * d;
  const det = a * A + b * B + c * C;
  if (!Number.isFinite(det) || Math.abs(det) < 1e-3) return null;
  const invDet = 1.0 / det;
  return [
    A * invDet, D * invDet, G * invDet,
    B * invDet, E * invDet, H * invDet,
    C * invDet, F * invDet, I * invDet,
  ];
}

function unmixRgbChannels(rgba, width, height) {
  const totalPx = width * height;
  const needed = totalPx * 4;
  if (chBufSize !== needed) {
    chBufSize = needed;
    chBufR = new Uint8ClampedArray(needed);
    chBufG = new Uint8ClampedArray(needed);
    chBufB = new Uint8ClampedArray(needed);
  }

  // Estimate (K, R, G, B) primaries from sampled frame extrema to cancel crosstalk & AWB
  const step = Math.max(4, Math.floor(totalPx / 8000));
  let kSumR = 0, kSumG = 0, kSumB = 0, kCnt = 0;
  let rSumR = 0, rSumG = 0, rSumB = 0, rCnt = 0;
  let gSumR = 0, gSumG = 0, gSumB = 0, gCnt = 0;
  let bSumR = 0, bSumG = 0, bSumB = 0, bCnt = 0;
  let rMin = 255, rMax = 0, gMin = 255, gMax = 0, bMin = 255, bMax = 0;

  for (let p = 0; p < totalPx; p += step) {
    const o = p * 4;
    const r = rgba[o], g = rgba[o + 1], b = rgba[o + 2];
    if (r < rMin) rMin = r;
    if (r > rMax) rMax = r;
    if (g < gMin) gMin = g;
    if (g > gMax) gMax = g;
    if (b < bMin) bMin = b;
    if (b > bMax) bMax = b;
    const luma = (r * 77 + g * 150 + b * 29) >> 8;
    if (luma < 45) {
      kSumR += r; kSumG += g; kSumB += b; kCnt++;
    }
    const rDom = r - (g > b ? g : b);
    const gDom = g - (r > b ? r : b);
    const bDom = b - (r > g ? r : g);
    if (rDom > 70) { rSumR += r; rSumG += g; rSumB += b; rCnt++; }
    if (gDom > 70) { gSumR += r; gSumG += g; gSumB += b; gCnt++; }
    if (bDom > 70) { bSumR += r; bSumG += g; bSumB += b; bCnt++; }
  }

  let inv = null;
  let kR = 0, kG = 0, kB = 0;
  if (rCnt >= 10 && gCnt >= 10 && bCnt >= 10) {
    kR = kCnt >= 10 ? (kSumR / kCnt) : rMin;
    kG = kCnt >= 10 ? (kSumG / kCnt) : gMin;
    kB = kCnt >= 10 ? (kSumB / kCnt) : bMin;
    const mat = [
      (rSumR / rCnt) - kR, (gSumR / gCnt) - kR, (bSumR / bCnt) - kR,
      (rSumG / rCnt) - kG, (gSumG / gCnt) - kG, (bSumG / bCnt) - kG,
      (rSumB / rCnt) - kB, (gSumB / gCnt) - kB, (bSumB / bCnt) - kB,
    ];
    inv = invert3x3(mat);
  }

  if (inv) {
    const m0 = inv[0] * 255, m1 = inv[1] * 255, m2 = inv[2] * 255;
    const m3 = inv[3] * 255, m4 = inv[4] * 255, m5 = inv[5] * 255;
    const m6 = inv[6] * 255, m7 = inv[7] * 255, m8 = inv[8] * 255;
    for (let o = 0; o < needed; o += 4) {
      const dr = rgba[o] - kR;
      const dg = rgba[o + 1] - kG;
      const db = rgba[o + 2] - kB;
      const ur = m0 * dr + m1 * dg + m2 * db;
      const ug = m3 * dr + m4 * dg + m5 * db;
      const ub = m6 * dr + m7 * dg + m8 * db;
      chBufR[o] = chBufR[o + 1] = chBufR[o + 2] = ur; chBufR[o + 3] = 255;
      chBufG[o] = chBufG[o + 1] = chBufG[o + 2] = ug; chBufG[o + 3] = 255;
      chBufB[o] = chBufB[o + 1] = chBufB[o + 2] = ub; chBufB[o + 3] = 255;
    }
  } else {
    const rScale = 255.0 / Math.max(16, rMax - rMin);
    const gScale = 255.0 / Math.max(16, gMax - gMin);
    const bScale = 255.0 / Math.max(16, bMax - bMin);
    for (let o = 0; o < needed; o += 4) {
      const ur = (rgba[o] - rMin) * rScale;
      const ug = (rgba[o + 1] - gMin) * gScale;
      const ub = (rgba[o + 2] - bMin) * bScale;
      chBufR[o] = chBufR[o + 1] = chBufR[o + 2] = ur; chBufR[o + 3] = 255;
      chBufG[o] = chBufG[o + 1] = chBufG[o + 2] = ug; chBufG[o + 3] = 255;
      chBufB[o] = chBufB[o + 1] = chBufB[o + 2] = ub; chBufB[o + 3] = 255;
    }
  }

  return [
    new ImageData(chBufR, width, height),
    new ImageData(chBufG, width, height),
    new ImageData(chBufB, width, height),
  ];
}

self.onmessage = async (ev) => {
  const msg = ev.data;
  if (!msg) return;
  if (msg.type === "init") {
    await initZxing(msg.wasmUrl || "/wasm/zxing_reader.wasm");
    return;
  }
  if (msg.type === "scan") {
    if (!zxingReady) {
      self.postMessage({
        type: "result",
        id: msg.id,
        texts: [],
        boxes: [],
        width: msg.width || 0,
        height: msg.height || 0,
        isColor: false,
        ms: 0,
        error: initError || "not ready",
      });
      return;
    }
    const t0 = performance.now();
    try {
      let clamped = null;
      let width = msg.width || 0;
      let height = msg.height || 0;

      if (msg.bitmap) {
        // Direct lossless fast-path: zero JPEG encode/decode, zero disk I/O!
        const decoded = await decodeBitmapToRgba(msg.bitmap);
        clamped = decoded.clamped;
        width = decoded.width;
        height = decoded.height;
      } else if (msg.opfsFile) {
        const blob = await readAndDeleteOpfsBlob(msg.opfsFile);
        if (!blob) {
          self.postMessage({
            type: "result",
            id: msg.id,
            texts: [],
            boxes: [],
            width,
            height,
            isColor: false,
            bytesReleased: msg.bytes || 0,
            storageTier: msg.storageTier || "opfs",
            probeOnly: !!msg.probeOnly,
            hasContrast: !!msg.hasContrast,
            ms: Math.round(performance.now() - t0),
          });
          return;
        }
        const decoded = await decodeBlobToRgba(blob);
        clamped = decoded.clamped;
        width = decoded.width;
        height = decoded.height;
      } else if (msg.idbKey) {
        const blob = await readAndDeleteIdbBlob(msg.idbKey);
        if (!blob) {
          self.postMessage({
            type: "result",
            id: msg.id,
            texts: [],
            boxes: [],
            width,
            height,
            isColor: false,
            bytesReleased: msg.bytes || 0,
            storageTier: msg.storageTier || "idb",
            probeOnly: !!msg.probeOnly,
            hasContrast: !!msg.hasContrast,
            ms: Math.round(performance.now() - t0),
          });
          return;
        }
        const decoded = await decodeBlobToRgba(blob);
        clamped = decoded.clamped;
        width = decoded.width;
        height = decoded.height;
      } else if (msg.blob) {
        const decoded = await decodeBlobToRgba(msg.blob);
        clamped = decoded.clamped;
        width = decoded.width;
        height = decoded.height;
      } else {
        clamped = new Uint8ClampedArray(msg.buffer);
      }

      const isColor = detectColorQrFrame(clamped, width, height);
      const seenText = new Set();
      const texts = [];
      const boxes = [];

      const collect = (list) => {
        for (const r of list) {
          if (!r || !r.text) continue;
          if (seenText.has(r.text)) continue;
          seenText.add(r.text);
          texts.push(r.text);
          const box = extractBox(r.position);
          if (box) boxes.push(box);
        }
      };

      const fastOpts = {
        formats: ["QRCode"],
        tryHarder: false,
        tryRotate: false,
        tryDownscale: false,
        tryInvert: false,
        maxNumberOfSymbols: 8,
        binarizer: "LocalAverage",
      };

      const allowHarder = msg.allowHarder !== false && !msg.probeOnly;

      if (isColor) {
        // 3-channel RGB color-multiplexed QR decoding (up to 24 logical tiles per frame)
        const channels = unmixRgbChannels(clamped, width, height);
        for (const chImg of channels) {
          const res = await ZXingWASM.readBarcodes(chImg, fastOpts);
          collect(res);
          if (allowHarder && res.length > 0 && res.length < 6) {
            const harder = await ZXingWASM.readBarcodes(chImg, {
              ...fastOpts,
              tryHarder: true,
              tryDownscale: true,
            });
            collect(harder);
          }
        }
      } else {
        // Monochrome 8-tile QR decoding (single ultra-fast native pass ~13ms)
        const imgData = new ImageData(clamped, width, height);
        let results = await ZXingWASM.readBarcodes(imgData, fastOpts);
        if (allowHarder && results.length > 0 && results.length < 6) {
          const harder = await ZXingWASM.readBarcodes(imgData, {
            ...fastOpts,
            tryHarder: true,
            tryDownscale: true,
          });
          if (harder.length > results.length) results = harder;
        }
        collect(results);
      }

      self.postMessage({
        type: "result",
        id: msg.id,
        texts,
        boxes,
        width,
        height,
        isColor,
        bytesReleased: msg.bytes || 0,
        storageTier: msg.storageTier || "direct",
        fromSpool: !!msg.fromSpool,
        probeOnly: !!msg.probeOnly,
        hasContrast: !!msg.hasContrast,
        ms: Math.round(performance.now() - t0),
      });
    } catch (err) {
      self.postMessage({
        type: "result",
        id: msg.id,
        texts: [],
        boxes: [],
        width: msg.width || 0,
        height: msg.height || 0,
        isColor: false,
        bytesReleased: msg.bytes || 0,
        storageTier: msg.storageTier || "direct",
        probeOnly: !!msg.probeOnly,
        hasContrast: !!msg.hasContrast,
        ms: Math.round(performance.now() - t0),
        error: String(err && err.message ? err.message : err),
      });
    }
  }
};
