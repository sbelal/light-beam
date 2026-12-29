/* Off-main-thread Web Worker running offline ZXing-C++ WASM QR decoding for light-beam. */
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

self.onmessage = async (ev) => {
  const msg = ev.data;
  if (!msg) return;
  if (msg.type === "init") {
    await initZxing(msg.wasmUrl || "/wasm/zxing_reader.wasm");
    return;
  }
  if (msg.type === "scan") {
    if (!zxingReady) {
      self.postMessage({ type: "result", id: msg.id, texts: [], ms: 0, error: initError || "not ready" });
      return;
    }
    const t0 = performance.now();
    try {
      const clamped = new Uint8ClampedArray(msg.buffer);
      const imgData = new ImageData(clamped, msg.width, msg.height);
      const results = await ZXingWASM.readBarcodes(imgData, {
        formats: ["QRCode"],
        tryHarder: true,
        tryRotate: true,
        tryDownscale: true,
        tryInvert: false,
        binarizer: "LocalAverage",
      });
      const texts = [];
      for (const r of results) {
        if (r && r.text) texts.push(r.text);
      }
      self.postMessage({
        type: "result",
        id: msg.id,
        texts,
        ms: Math.round(performance.now() - t0),
      });
    } catch (err) {
      self.postMessage({
        type: "result",
        id: msg.id,
        texts: [],
        ms: Math.round(performance.now() - t0),
        error: String(err && err.message ? err.message : err),
      });
    }
  }
};
