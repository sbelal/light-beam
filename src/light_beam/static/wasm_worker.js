/* Off-main-thread Web Worker running offline ZXing-C++ WASM QR decoding for light-beam.
 *
 * Returns both decoded QR texts AND per-tile bounding boxes so the capture UI can
 * render real-time camera alignment coaching ("NO QR FOUND", "PLACE CAMERA CLOSER",
 * "MOVE LEFT/RIGHT/UP/DOWN", "ALIGNED") without stalling the camera producer loop.
 */
"use strict";

let zxingReady = false;
let initError = null;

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
    self.postMessage({ type: "ready", engine: "zxing-wasm" });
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
        ms: 0,
        error: initError || "not ready",
      });
      return;
    }
    const t0 = performance.now();
    try {
      const clamped = new Uint8ClampedArray(msg.buffer);
      const imgData = new ImageData(clamped, msg.width, msg.height);

      // Pass 1: ultra-fast native-resolution scan (~12ms on aligned 1080p frames; stops at 8 tiles)
      let results = await ZXingWASM.readBarcodes(imgData, {
        formats: ["QRCode"],
        tryHarder: false,
        tryRotate: false,
        tryDownscale: false,
        tryInvert: false,
        maxNumberOfSymbols: 8,
        binarizer: "LocalAverage",
      });

      // Pass 2: escalate only if partial tiles (1..6) were spotted (or 0 with high contrast on non-probe)
      if (results.length > 0 && results.length < 7 && !msg.probeOnly) {
        const harder = await ZXingWASM.readBarcodes(imgData, {
          formats: ["QRCode"],
          tryHarder: true,
          tryRotate: true,
          tryDownscale: true,
          tryInvert: false,
          maxNumberOfSymbols: 8,
          binarizer: "LocalAverage",
        });
        if (harder.length > results.length) {
          results = harder;
        }
      }

      const seenText = new Set();
      const texts = [];
      const boxes = [];
      for (const r of results) {
        if (!r || !r.text) continue;
        if (seenText.has(r.text)) continue;
        seenText.add(r.text);
        texts.push(r.text);
        const box = extractBox(r.position);
        if (box) boxes.push(box);
      }

      self.postMessage({
        type: "result",
        id: msg.id,
        texts,
        boxes,
        width: msg.width,
        height: msg.height,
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
        probeOnly: !!msg.probeOnly,
        hasContrast: !!msg.hasContrast,
        ms: Math.round(performance.now() - t0),
        error: String(err && err.message ? err.message : err),
      });
    }
  }
};
