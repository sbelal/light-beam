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

// Precomputed sRGB -> Linear light lookup table (obeys physical monitor photon superposition)
const SRGB_TO_LIN = new Float32Array(256);
for (let i = 0; i < 256; i++) {
  const s = i / 255.0;
  SRGB_TO_LIN[i] = s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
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
    if ((mx - mn) >= 35) {
      vivid++;
      if (r - (g > b ? g : b) >= 20) rDomCnt++;
      if (g - (r > b ? r : b) >= 20) gDomCnt++;
      if (b - (r > g ? r : g) >= 20) bDomCnt++;
    }
    sampled++;
  }
  if (sampled <= 0 || (vivid / sampled) < 0.06) return false;
  // Require all 3 vivid primaries so wooden desks, warm lamps, or colorful walls
  // around a monochrome monitor never falsely trigger 3-channel color unmixing,
  // while glare-lifted or warm-AWB RGB color frames still trigger reliably.
  const minPrimary = Math.max(4, sampled * 0.003);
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
  if (!Number.isFinite(det) || Math.abs(det) < 1e-4) return null;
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
    // Pre-fill alpha channel once so the hot pixel loop skips alpha writes
    for (let o = 3; o < needed; o += 4) {
      chBufR[o] = 255;
      chBufG[o] = 255;
      chBufB[o] = 255;
    }
  }

  // Pass 1: locate bounding box of vivid color pixels (the monitor screen region,
  // excluding dark room/bezel pixels so monitor black-level + ambient glare K is exact!)
  const strideY = Math.max(2, Math.floor(height / 90));
  const strideX = Math.max(2, Math.floor(width / 160));
  let vMinX = width, vMinY = height, vMaxX = 0, vMaxY = 0, vividCnt = 0;
  for (let y = 0; y < height; y += strideY) {
    const row = y * width;
    for (let x = 0; x < width; x += strideX) {
      const o = (row + x) * 4;
      const r = rgba[o], g = rgba[o + 1], b = rgba[o + 2];
      const mx = r > g ? (r > b ? r : b) : (g > b ? g : b);
      const mn = r < g ? (r < b ? r : b) : (g < b ? g : b);
      if ((mx - mn) >= 35) {
        if (x < vMinX) vMinX = x;
        if (x > vMaxX) vMaxX = x;
        if (y < vMinY) vMinY = y;
        if (y > vMaxY) vMaxY = y;
        vividCnt++;
      }
    }
  }

  let bx0 = 0, by0 = 0, bx1 = width, by1 = height;
  if (vividCnt >= 20 && (vMaxX - vMinX) > width * 0.15 && (vMaxY - vMinY) > height * 0.15) {
    const padX = Math.floor((vMaxX - vMinX) * 0.05);
    const padY = Math.floor((vMaxY - vMinY) * 0.05);
    bx0 = vMinX + padX;
    bx1 = vMaxX - padX;
    by0 = vMinY + padY;
    by1 = vMaxY - padY;
  }

  // Pass 2: sample ~5000 pixels strictly inside the screen region in linear light
  // and estimate (K, R, G, B) primaries via top-percentile quantiles (no brittle cutoff!)
  const bw = Math.max(1, bx1 - bx0);
  const bh = Math.max(1, by1 - by0);
  const sy = Math.max(1, Math.floor(bh / 70));
  const sx = Math.max(1, Math.floor(bw / 90));
  const samples = [];
  let rMin = 1.0, rMax = 0.0, gMin = 1.0, gMax = 0.0, bMin = 1.0, bMax = 0.0;
  for (let y = by0; y < by1; y += sy) {
    const row = y * width;
    for (let x = bx0; x < bx1; x += sx) {
      const o = (row + x) * 4;
      const lr = SRGB_TO_LIN[rgba[o]];
      const lg = SRGB_TO_LIN[rgba[o + 1]];
      const lb = SRGB_TO_LIN[rgba[o + 2]];
      if (lr < rMin) rMin = lr;
      if (lr > rMax) rMax = lr;
      if (lg < gMin) gMin = lg;
      if (lg > gMax) gMax = lg;
      if (lb < bMin) bMin = lb;
      if (lb > bMax) bMax = lb;
      samples.push([lr, lg, lb]);
    }
  }

  let inv = null;
  let kR = rMin, kG = gMin, kB = bMin;
  if (samples.length >= 64) {
    const n = samples.length;
    const kTop = Math.max(12, Math.floor(n * 0.025));
    const pTop = Math.max(12, Math.floor(n * 0.015));

    const byLuma = samples.slice().sort((a, b) => (a[0] + a[1] + a[2]) - (b[0] + b[1] + b[2]));
    const byR = samples.slice().sort((a, b) => (b[0] - Math.max(b[1], b[2])) - (a[0] - Math.max(a[1], a[2])));
    const byG = samples.slice().sort((a, b) => (b[1] - Math.max(b[0], b[2])) - (a[1] - Math.max(a[0], a[2])));
    const byB = samples.slice().sort((a, b) => (b[2] - Math.max(b[0], b[1])) - (a[2] - Math.max(a[0], a[1])));

    const avgTop = (arr, cnt) => {
      let sr = 0, sg = 0, sb = 0;
      const c = Math.min(cnt, arr.length);
      for (let i = 0; i < c; i++) {
        sr += arr[i][0];
        sg += arr[i][1];
        sb += arr[i][2];
      }
      return [sr / c, sg / c, sb / c];
    };

    const kP = avgTop(byLuma, kTop);
    const rP = avgTop(byR, pTop);
    const gP = avgTop(byG, pTop);
    const bP = avgTop(byB, pTop);

    kR = Math.min(kP[0], gP[0], bP[0]);
    kG = Math.min(kP[1], rP[1], bP[1]);
    kB = Math.min(kP[2], rP[2], gP[2]);

    const mat = [
      rP[0] - kR, gP[0] - kR, bP[0] - kR,
      rP[1] - kG, gP[1] - kG, bP[1] - kG,
      rP[2] - kB, gP[2] - kB, bP[2] - kB,
    ];
    inv = invert3x3(mat);
  }

  if (inv) {
    const m0 = inv[0] * 255, m1 = inv[1] * 255, m2 = inv[2] * 255;
    const m3 = inv[3] * 255, m4 = inv[4] * 255, m5 = inv[5] * 255;
    const m6 = inv[6] * 255, m7 = inv[7] * 255, m8 = inv[8] * 255;
    for (let o = 0; o < needed; o += 4) {
      const dr = SRGB_TO_LIN[rgba[o]] - kR;
      const dg = SRGB_TO_LIN[rgba[o + 1]] - kG;
      const db = SRGB_TO_LIN[rgba[o + 2]] - kB;
      const ur = m0 * dr + m1 * dg + m2 * db;
      const ug = m3 * dr + m4 * dg + m5 * db;
      const ub = m6 * dr + m7 * dg + m8 * db;
      chBufR[o] = chBufR[o + 1] = chBufR[o + 2] = ur;
      chBufG[o] = chBufG[o + 1] = chBufG[o + 2] = ug;
      chBufB[o] = chBufB[o + 1] = chBufB[o + 2] = ub;
    }
  } else {
    const rScale = 255.0 / Math.max(0.05, rMax - rMin);
    const gScale = 255.0 / Math.max(0.05, gMax - gMin);
    const bScale = 255.0 / Math.max(0.05, bMax - bMin);
    for (let o = 0; o < needed; o += 4) {
      const ur = (SRGB_TO_LIN[rgba[o]] - rMin) * rScale;
      const ug = (SRGB_TO_LIN[rgba[o + 1]] - gMin) * gScale;
      const ub = (SRGB_TO_LIN[rgba[o + 2]] - bMin) * bScale;
      chBufR[o] = chBufR[o + 1] = chBufR[o + 2] = ur;
      chBufG[o] = chBufG[o + 1] = chBufG[o + 2] = ug;
      chBufB[o] = chBufB[o + 1] = chBufB[o + 2] = ub;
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
