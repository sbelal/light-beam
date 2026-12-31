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

// Reusable offscreen RGBA & YCrCb chroma-deconvolution buffers (zero per-frame GC churn)
let chBufSize = 0;
let chBufR = null;
let chBufG = null;
let chBufB = null;
let yPlaneBuf = null;
let yTmpBuf = null;
let yBlurBuf = null;
let crHalfBuf = null;
let cbHalfBuf = null;
let hTmpBuf = null;
let crBlurHBuf = null;
let cbBlurHBuf = null;
let halfBufLen = 0;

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

function blur3Int(src, tmp, dst, w, h) {
  if (w < 3 || h < 3) {
    dst.set(src);
    return;
  }
  for (let y = 0; y < h; y++) {
    const r = y * w;
    tmp[r] = src[r];
    for (let x = 1; x < w - 1; x++) {
      const i = r + x;
      tmp[i] = (src[i - 1] + (src[i] << 1) + src[i + 1] + 2) >> 2;
    }
    tmp[r + w - 1] = src[r + w - 1];
  }
  for (let x = 0; x < w; x++) {
    dst[x] = tmp[x];
    dst[(h - 1) * w + x] = tmp[(h - 1) * w + x];
  }
  for (let y = 1; y < h - 1; y++) {
    const r = y * w;
    for (let x = 0; x < w; x++) {
      const i = r + x;
      dst[i] = (tmp[i - w] + (tmp[i] << 1) + tmp[i + w] + 2) >> 2;
    }
  }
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
  if (!Number.isFinite(det) || Math.abs(det) < 1e-3) return null;
  const invDet = 1.0 / det;
  return [
    A * invDet, D * invDet, G * invDet,
    B * invDet, E * invDet, H * invDet,
    C * invDet, F * invDet, I * invDet,
  ];
}

/**
 * Chroma-Deconvolved + Damped 3x3 RGB Color Unmixer.
 *
 * Phone cameras deliver YUV 4:2:0 video where Y (59% Green) is razor-sharp while Cr/Cb
 * (Red/Blue) are low-pass filtered at half resolution—causing Green QR edges to ghost
 * into R and B. This restores Cr/Cb sharpness at native half-res, bandwidth-matches Y
 * for R/B (keeping G unblurred), and applies damped screen-bounded 3x3 crosstalk unmixing.
 */
function unmixRgbChannels(rgba, width, height) {
  const totalPx = width * height;
  const needed = totalPx * 4;
  const hw = (width + 1) >> 1;
  const hh = (height + 1) >> 1;
  const halfPx = hw * hh;

  if (chBufSize !== needed || halfBufLen !== halfPx) {
    chBufSize = needed;
    halfBufLen = halfPx;
    chBufR = new Uint8ClampedArray(needed);
    chBufG = new Uint8ClampedArray(needed);
    chBufB = new Uint8ClampedArray(needed);
    for (let o = 3; o < needed; o += 4) {
      chBufR[o] = 255;
      chBufG[o] = 255;
      chBufB[o] = 255;
    }
    yPlaneBuf = new Int16Array(totalPx);
    yTmpBuf = new Int16Array(totalPx);
    yBlurBuf = new Int16Array(totalPx);
    crHalfBuf = new Int16Array(halfPx);
    cbHalfBuf = new Int16Array(halfPx);
    hTmpBuf = new Int16Array(halfPx);
    crBlurHBuf = new Int16Array(halfPx);
    cbBlurHBuf = new Int16Array(halfPx);
  }

  // 1. Extract full-res integer Y and native 4:2:0 half-res Cr/Cb
  for (let y = 0; y < height; y++) {
    const row = y * width;
    const isEvenY = (y & 1) === 0;
    const hRow = (y >> 1) * hw;
    for (let x = 0; x < width; x++) {
      const p = row + x;
      const o = p << 2;
      const r = rgba[o], g = rgba[o + 1], b = rgba[o + 2];
      const yv = (77 * r + 150 * g + 29 * b) >> 8;
      yPlaneBuf[p] = yv;
      if (isEvenY && (x & 1) === 0) {
        const hp = hRow + (x >> 1);
        crHalfBuf[hp] = ((r - yv) * 183) >> 8;
        cbHalfBuf[hp] = ((b - yv) * 144) >> 8;
      }
    }
  }

  // 2. Separable integer 3-tap blur on Y (matches chroma bandwidth for R/B)
  //    and on half-res Cr/Cb (reverses 4:2:0 low-pass chroma blur at 4x fewer pixels)
  blur3Int(yPlaneBuf, yTmpBuf, yBlurBuf, width, height);
  blur3Int(crHalfBuf, hTmpBuf, crBlurHBuf, hw, hh);
  blur3Int(cbHalfBuf, hTmpBuf, cbBlurHBuf, hw, hh);

  // 3. Locate vivid color bounding box (monitor screen region, excluding dark room bezel)
  const strideY = Math.max(2, Math.floor(height / 80));
  const strideX = Math.max(2, Math.floor(width / 120));
  let vMinX = width, vMinY = height, vMaxX = 0, vMaxY = 0, vividCnt = 0;
  for (let y = 0; y < height; y += strideY) {
    const row = y * width;
    for (let x = 0; x < width; x += strideX) {
      const o = (row + x) << 2;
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

  // 4. Sample chroma-restored pixels inside screen region and estimate (K, R, G, B) primaries
  const alphaCr = 1.6;
  const alphaCb = 1.8;
  const sy = Math.max(1, Math.floor((by1 - by0) / 70));
  const sx = Math.max(1, Math.floor((bx1 - bx0) / 90));
  const samples = [];
  for (let y = by0; y < by1; y += sy) {
    const row = y * width;
    const hRow = (y >> 1) * hw;
    for (let x = bx0; x < bx1; x += sx) {
      const p = row + x;
      const o = p << 2;
      const hp = hRow + (x >> 1);
      const yv = yPlaneBuf[p];
      const cr = ((rgba[o] - yv) * 183) >> 8;
      const cb = ((rgba[o + 2] - yv) * 144) >> 8;
      const crS = cr + alphaCr * (cr - crBlurHBuf[hp]);
      const cbS = cb + alphaCb * (cb - cbBlurHBuf[hp]);
      let rc = yBlurBuf[p] + 1.4025 * crS;
      if (rc < 0) rc = 0; else if (rc > 255) rc = 255;
      const gc = rgba[o + 1];
      let bc = yBlurBuf[p] + 1.7730 * cbS;
      if (bc < 0) bc = 0; else if (bc > 255) bc = 255;
      samples.push([rc, gc, bc]);
    }
  }

  let kR = 0, kG = 0, kB = 0;
  let m0 = 1, m1 = 0, m2 = 0, m3 = 0, m4 = 1, m5 = 0, m6 = 0, m7 = 0, m8 = 1;
  if (samples.length >= 64) {
    const n = samples.length;
    const kTop = Math.max(12, Math.floor(n * 0.025));
    const pTop = Math.max(12, Math.floor(n * 0.015));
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
    const kP = avgTop(samples.slice().sort((a, b) => (a[0] + a[1] + a[2]) - (b[0] + b[1] + b[2])), kTop);
    const rP = avgTop(samples.slice().sort((a, b) => (b[0] - Math.max(b[1], b[2])) - (a[0] - Math.max(a[1], a[2]))), pTop);
    const gP = avgTop(samples.slice().sort((a, b) => (b[1] - Math.max(b[0], b[2])) - (a[1] - Math.max(a[0], a[2]))), pTop);
    const bP = avgTop(samples.slice().sort((a, b) => (b[2] - Math.max(b[0], b[1])) - (a[2] - Math.max(a[0], a[1]))), pTop);

    kR = Math.min(kP[0], gP[0], bP[0]);
    kG = Math.min(kP[1], rP[1], bP[1]);
    kB = Math.min(kP[2], rP[2], gP[2]);

    const inv = invert3x3([
      rP[0] - kR, gP[0] - kR, bP[0] - kR,
      rP[1] - kG, gP[1] - kG, bP[1] - kG,
      rP[2] - kB, gP[2] - kB, bP[2] - kB,
    ]);
    const dR = 255.0 / Math.max(20, rP[0] - kR);
    const dG = 255.0 / Math.max(20, gP[1] - kG);
    const dB = 255.0 / Math.max(20, bP[2] - kB);
    // Damped 3x3 unmixing (72% inverse + 28% diagonal stretch) cancels crosstalk & AWB
    // cleanly without collapsing White highlights or midtones on real smartphone ISPs.
    m0 = inv ? (0.72 * inv[0] * 255.0 + 0.28 * dR) : dR;
    m1 = inv ? (0.72 * inv[1] * 255.0) : 0;
    m2 = inv ? (0.72 * inv[2] * 255.0) : 0;
    m3 = inv ? (0.72 * inv[3] * 255.0) : 0;
    m4 = inv ? (0.72 * inv[4] * 255.0 + 0.28 * dG) : dG;
    m5 = inv ? (0.72 * inv[5] * 255.0) : 0;
    m6 = inv ? (0.72 * inv[6] * 255.0) : 0;
    m7 = inv ? (0.72 * inv[7] * 255.0) : 0;
    m8 = inv ? (0.72 * inv[8] * 255.0 + 0.28 * dB) : dB;
  }

  // 5. Fused output pass: chroma-deconvolved R/B + sharp G + damped 3x3 unmixing
  for (let y = 0; y < height; y++) {
    const row = y * width;
    const hRow = (y >> 1) * hw;
    for (let x = 0; x < width; x++) {
      const p = row + x;
      const o = p << 2;
      const hp = hRow + (x >> 1);
      const yv = yPlaneBuf[p];
      const cr = ((rgba[o] - yv) * 183) >> 8;
      const cb = ((rgba[o + 2] - yv) * 144) >> 8;
      const crS = cr + alphaCr * (cr - crBlurHBuf[hp]);
      const cbS = cb + alphaCb * (cb - cbBlurHBuf[hp]);
      let rc = yBlurBuf[p] + 1.4025 * crS;
      if (rc < 0) rc = 0; else if (rc > 255) rc = 255;
      const gc = rgba[o + 1];
      let bc = yBlurBuf[p] + 1.7730 * cbS;
      if (bc < 0) bc = 0; else if (bc > 255) bc = 255;

      const dr = rc - kR;
      const dg = gc - kG;
      const db = bc - kB;
      chBufR[o] = chBufR[o + 1] = chBufR[o + 2] = m0 * dr + m1 * dg + m2 * db;
      chBufG[o] = chBufG[o + 1] = chBufG[o + 2] = m3 * dr + m4 * dg + m5 * db;
      chBufB[o] = chBufB[o + 1] = chBufB[o + 2] = m6 * dr + m7 * dg + m8 * db;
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
