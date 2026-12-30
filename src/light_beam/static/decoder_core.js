/* light-beam browser/worker/Node protocol & Reed-Solomon decoder core.
 * Zero external dependencies — matches Python light_beam.protocol, base45, and erasure bit-for-bit.
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.LightBeamCore = factory();
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const BASE45_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:";
  const BASE45_MAP = new Int16Array(128).fill(-1);
  for (let i = 0; i < BASE45_ALPHABET.length; i++) {
    BASE45_MAP[BASE45_ALPHABET.charCodeAt(i)] = i;
  }

  // IEEE CRC-32 table
  const CRC_TABLE = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
    CRC_TABLE[n] = c >>> 0;
  }

  function crc32(bytes, start = 0, end = bytes.length) {
    let c = 0xFFFFFFFF;
    for (let i = start; i < end; i++) {
      c = CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
    }
    return (c ^ 0xFFFFFFFF) >>> 0;
  }

  function crc32Two(a, aEnd, b) {
    let c = 0xFFFFFFFF;
    for (let i = 0; i < aEnd; i++) c = CRC_TABLE[(c ^ a[i]) & 0xFF] ^ (c >>> 8);
    for (let i = 0; i < b.length; i++) c = CRC_TABLE[(c ^ b[i]) & 0xFF] ^ (c >>> 8);
    return (c ^ 0xFFFFFFFF) >>> 0;
  }

  function b45decode(text) {
    const n = text.length;
    if (n % 3 === 1) throw new Error("Invalid Base45 length");
    const outLen = Math.floor(n / 3) * 2 + (n % 3 === 2 ? 1 : 0);
    const out = new Uint8Array(outLen);
    let o = 0;
    let i = 0;
    while (i + 2 < n) {
      const c0 = text.charCodeAt(i);
      const c1 = text.charCodeAt(i + 1);
      const c2 = text.charCodeAt(i + 2);
      const v0 = c0 < 128 ? BASE45_MAP[c0] : -1;
      const v1 = c1 < 128 ? BASE45_MAP[c1] : -1;
      const v2 = c2 < 128 ? BASE45_MAP[c2] : -1;
      if (v0 < 0 || v1 < 0 || v2 < 0) throw new Error("Invalid Base45 character");
      const v = v0 + v1 * 45 + v2 * 2025;
      if (v > 0xFFFF) throw new Error("Base45 triplet overflow");
      out[o++] = v >>> 8;
      out[o++] = v & 0xFF;
      i += 3;
    }
    if (i < n) {
      const c0 = text.charCodeAt(i);
      const c1 = text.charCodeAt(i + 1);
      const v0 = c0 < 128 ? BASE45_MAP[c0] : -1;
      const v1 = c1 < 128 ? BASE45_MAP[c1] : -1;
      if (v0 < 0 || v1 < 0) throw new Error("Invalid Base45 character");
      const v = v0 + v1 * 45;
      if (v > 0xFF) throw new Error("Base45 pair overflow");
      out[o++] = v;
    }
    return out;
  }

  // --- GF(256) arithmetic (prim=0x11d, generator=2, fcr=0; matches Python reedsolo) ---
  const GF_EXP = new Uint8Array(512);
  const GF_LOG = new Uint8Array(256);
  {
    let x = 1;
    for (let i = 0; i < 255; i++) {
      GF_EXP[i] = x;
      GF_LOG[x] = i;
      x <<= 1;
      if (x & 0x100) x ^= 0x11D;
    }
    for (let i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255];
  }

  function gfMul(a, b) {
    return (a === 0 || b === 0) ? 0 : GF_EXP[GF_LOG[a] + GF_LOG[b]];
  }

  function gfInv(a) {
    if (a === 0) throw new Error("GF(256) division by zero");
    return GF_EXP[255 - GF_LOG[a]];
  }

  function gfInvertMatrix(mat) {
    const n = mat.length;
    const aug = new Array(n);
    for (let r = 0; r < n; r++) {
      const row = new Uint8Array(2 * n);
      for (let c = 0; c < n; c++) row[c] = mat[r][c];
      row[n + r] = 1;
      aug[r] = row;
    }
    for (let col = 0; col < n; col++) {
      let pivot = -1;
      for (let r = col; r < n; r++) {
        if (aug[r][col] !== 0) { pivot = r; break; }
      }
      if (pivot < 0) throw new Error("Singular GF(256) erasure matrix");
      if (pivot !== col) {
        const tmp = aug[col]; aug[col] = aug[pivot]; aug[pivot] = tmp;
      }
      const invP = gfInv(aug[col][col]);
      const pRow = aug[col];
      for (let c = 0; c < 2 * n; c++) pRow[c] = gfMul(pRow[c], invP);
      for (let r = 0; r < n; r++) {
        if (r === col) continue;
        const factor = aug[r][col];
        if (factor === 0) continue;
        const tRow = aug[r];
        for (let c = 0; c < 2 * n; c++) {
          tRow[c] ^= gfMul(factor, pRow[c]);
        }
      }
    }
    const inv = new Array(n);
    for (let r = 0; r < n; r++) {
      inv[r] = aug[r].subarray(n, 2 * n);
    }
    return inv;
  }

  function decodeShards(presentMap, dataCount, parityCount, shardLen) {
    const total = dataCount + parityCount;
    if (presentMap.size < dataCount) {
      throw new Error(`Need at least ${dataCount} shards, got ${presentMap.size}`);
    }
    // Fast path: all data shards present
    let allData = true;
    for (let i = 0; i < dataCount; i++) {
      if (!presentMap.has(i)) { allData = false; break; }
    }
    if (allData) {
      const out = new Array(dataCount);
      for (let i = 0; i < dataCount; i++) {
        const s = presentMap.get(i);
        if (s.length !== shardLen) throw new Error("Shard length mismatch");
        out[i] = s;
      }
      return out;
    }

    // Pick exactly dataCount + (optional extra) or use all available; we only need total - e >= dataCount
    const erasePos = [];
    for (let i = 0; i < total; i++) {
      if (!presentMap.has(i)) erasePos.push(i);
    }
    const e = erasePos.length;
    if (e > parityCount) {
      throw new Error(`Too many erasures (${e}) for ${parityCount} parity shards`);
    }

    // Build e x e Vandermonde matrix A[j][r] = (alpha^(n - 1 - erasePos[r]))^j
    const mat = new Array(e);
    for (let j = 0; j < e; j++) {
      const row = new Uint8Array(e);
      for (let r = 0; r < e; r++) {
        const exp = ((total - 1 - erasePos[r]) * j) % 255;
        row[r] = GF_EXP[exp];
      }
      mat[j] = row;
    }
    const invMat = gfInvertMatrix(mat);

    // Precompute evaluation weights for present shards: W[j][idx] = alpha^(j * (total - 1 - idx))
    const presentIndices = [];
    const presentArrays = [];
    for (const [idx, arr] of presentMap.entries()) {
      if (idx < 0 || idx >= total || arr.length !== shardLen) {
        throw new Error("Invalid shard index or length");
      }
      presentIndices.push(idx);
      presentArrays.push(arr);
    }
    const pCount = presentIndices.length;
    const weights = new Array(e);
    for (let j = 0; j < e; j++) {
      const wRow = new Uint8Array(pCount);
      for (let pi = 0; pi < pCount; pi++) {
        const exp = ((total - 1 - presentIndices[pi]) * j) % 255;
        wRow[pi] = GF_EXP[exp];
      }
      weights[j] = wRow;
    }

    // Only materialize erased indices that fall in [0 .. dataCount - 1]
    const out = new Array(dataCount);
    const neededEraseRows = [];
    for (let i = 0; i < dataCount; i++) {
      if (presentMap.has(i)) {
        out[i] = presentMap.get(i);
      } else {
        out[i] = new Uint8Array(shardLen);
        neededEraseRows.push({ dataIdx: i, eraseRow: erasePos.indexOf(i) });
      }
    }

    const syn = new Uint8Array(e);
    for (let pos = 0; pos < shardLen; pos++) {
      for (let j = 0; j < e; j++) {
        const wRow = weights[j];
        let s = 0;
        for (let pi = 0; pi < pCount; pi++) {
          const val = presentArrays[pi][pos];
          if (val !== 0) s ^= gfMul(val, wRow[pi]);
        }
        syn[j] = s;
      }
      for (let m = 0; m < neededEraseRows.length; m++) {
        const { dataIdx, eraseRow } = neededEraseRows[m];
        const invRow = invMat[eraseRow];
        let y = 0;
        for (let j = 0; j < e; j++) {
          const sv = syn[j];
          if (sv !== 0) y ^= gfMul(invRow[j], sv);
        }
        out[dataIdx][pos] = y;
      }
    }
    return out;
  }

  // --- Wire Protocol (TilePacket 20B, LBF2 79B, LBR1 28B) ---
  const TILE_HEADER_SIZE = 20;
  const FRAME_HEADER_FIXED_SIZE = 79;
  const REPAIR_HEADER_FIXED_SIZE = 28;
  const textDecoder = new TextDecoder("utf-8");

  function hex32(n) {
    return (n >>> 0).toString(16).toUpperCase().padStart(8, "0");
  }

  function bytesToHex(bytes) {
    let s = "";
    for (let i = 0; i < bytes.length; i++) s += bytes[i].toString(16).padStart(2, "0");
    return s;
  }

  function unpackTile(raw) {
    if (raw.length < TILE_HEADER_SIZE) throw new Error("Tile too short");
    if (raw[0] !== 0x4C || raw[1] !== 0x42) throw new Error("Invalid tile magic");
    const dv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
    const version = dv.getUint8(2);
    if (version !== 1) throw new Error(`Unsupported version ${version}`);
    const transferId = dv.getUint32(3, false);
    const frameIndex = dv.getUint16(7, false);
    const totalFrames = dv.getUint16(9, false);
    const tileIndex = dv.getUint8(11);
    const dataTiles = dv.getUint8(12);
    const parityTiles = dv.getUint8(13);
    const shardLen = dv.getUint16(14, false);
    const expectedCrc = dv.getUint32(16, false);

    if (totalFrames < 1 || frameIndex >= totalFrames) throw new Error("Invalid frame index");
    if (dataTiles < 1 || tileIndex >= dataTiles + parityTiles) throw new Error("Invalid tile index");
    const shard = raw.subarray(TILE_HEADER_SIZE);
    if (shard.length !== shardLen) throw new Error("Shard length mismatch");

    const actualCrc = crc32Two(raw, TILE_HEADER_SIZE - 4, shard);
    if (actualCrc !== expectedCrc) throw new Error("Tile CRC mismatch");

    return {
      version,
      transferId,
      frameIndex,
      totalFrames,
      tileIndex,
      dataTiles,
      parityTiles,
      shardLen,
      shard,
    };
  }

  function unpackFrameBlock(raw) {
    if (raw.length < FRAME_HEADER_FIXED_SIZE) throw new Error("Frame block too short");
    if (raw[0] !== 0x4C || raw[1] !== 0x42 || raw[2] !== 0x46 || raw[3] !== 0x32) {
      throw new Error("Invalid LBF2 magic");
    }
    const dv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
    const transferId = dv.getUint32(4, false);
    const frameIndex = dv.getUint16(8, false);
    const totalFrames = dv.getUint16(10, false);
    const fileSizeHi = dv.getUint32(12, false);
    const fileSizeLo = dv.getUint32(16, false);
    const fileSize = fileSizeHi * 4294967296 + fileSizeLo;
    const fileSha256 = raw.slice(20, 52);
    const compression = dv.getUint8(52);
    const streamSize = dv.getUint32(53, false);
    const chunkOffset = dv.getUint32(57, false);
    const chunkLen = dv.getUint16(61, false);
    const nameLen = dv.getUint16(63, false);
    const pathLen = dv.getUint16(65, false);
    const batchId = dv.getUint32(67, false);
    const batchFrameIndex = dv.getUint32(71, false);
    const batchTotalFrames = dv.getUint32(75, false);

    if (totalFrames < 1 || frameIndex >= totalFrames) throw new Error("Invalid embedded frame index");
    if (batchTotalFrames < 1 || batchFrameIndex >= batchTotalFrames) throw new Error("Invalid batch index");
    if (compression !== 0 && compression !== 1) throw new Error("Unsupported compression");

    const needed = FRAME_HEADER_FIXED_SIZE + nameLen + pathLen + chunkLen;
    if (raw.length < needed) throw new Error("Frame block truncated");

    let pos = FRAME_HEADER_FIXED_SIZE;
    const fileName = textDecoder.decode(raw.subarray(pos, pos + nameLen));
    pos += nameLen;
    const filePath = textDecoder.decode(raw.subarray(pos, pos + pathLen));
    pos += pathLen;
    const chunkData = raw.slice(pos, pos + chunkLen);

    return {
      kind: "source",
      metadata: {
        transferId,
        frameIndex,
        totalFrames,
        fileName,
        filePath,
        fileSize,
        fileSha256,
        fileSha256Hex: bytesToHex(fileSha256),
        compression,
        streamSize,
        chunkOffset,
        chunkLen,
        batchId,
        batchFrameIndex,
        batchTotalFrames,
      },
      chunkData,
      rawBlock: raw.slice(0, needed),
    };
  }

  function unpackRepairBlock(raw) {
    if (raw.length < REPAIR_HEADER_FIXED_SIZE) throw new Error("Repair block too short");
    if (raw[0] !== 0x4C || raw[1] !== 0x42 || raw[2] !== 0x52 || raw[3] !== 0x31) {
      throw new Error("Invalid LBR1 magic");
    }
    const dv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
    const batchId = dv.getUint32(4, false);
    const batchTotalSource = dv.getUint32(8, false);
    const stripeId = dv.getUint16(12, false);
    const stripeStart = dv.getUint32(14, false);
    const stripeDataCount = dv.getUint16(18, false);
    const stripeParityCount = dv.getUint16(20, false);
    const repairIndex = dv.getUint16(22, false);
    const payloadLen = dv.getUint16(24, false);

    if (stripeDataCount < 1 || stripeParityCount < 1 || stripeDataCount + stripeParityCount > 255) {
      throw new Error("Invalid LBR1 stripe dimensions");
    }
    if (repairIndex >= stripeParityCount) throw new Error("Invalid LBR1 repair index");
    const needed = REPAIR_HEADER_FIXED_SIZE + payloadLen;
    if (raw.length < needed) throw new Error("LBR1 truncated");

    return {
      kind: "repair",
      batchId,
      batchTotalSource,
      stripeId,
      stripeStart,
      stripeDataCount,
      stripeParityCount,
      repairIndex,
      payload: raw.slice(REPAIR_HEADER_FIXED_SIZE, needed),
    };
  }

  function concatBytes(arrays) {
    let total = 0;
    for (const a of arrays) total += a.length;
    const out = new Uint8Array(total);
    let offset = 0;
    for (const a of arrays) {
      out.set(a, offset);
      offset += a.length;
    }
    return out;
  }

  function reconstructPayloadFromTiles(tileMap) {
    const sample = tileMap.values().next().value;
    const present = new Map();
    for (const [idx, pkt] of tileMap.entries()) present.set(idx, pkt.shard);
    const dataShards = decodeShards(present, sample.dataTiles, sample.parityTiles, sample.shardLen);
    const raw = concatBytes(dataShards);
    if (raw.length >= 4 && raw[0] === 0x4C && raw[1] === 0x42 && raw[2] === 0x52 && raw[3] === 0x31) {
      return unpackRepairBlock(raw);
    }
    return unpackFrameBlock(raw);
  }

  async function decompressBytes(bytes, format) {
    if (typeof DecompressionStream !== "undefined") {
      const ds = new DecompressionStream(format);
      const writer = ds.writable.getWriter();
      writer.write(bytes);
      writer.close();
      const resp = new Response(ds.readable);
      return new Uint8Array(await resp.arrayBuffer());
    }
    // Node.js fallback for automated tests
    if (typeof require === "function") {
      const zlib = require("zlib");
      const buf = format === "gzip" ? zlib.gunzipSync(bytes) : zlib.inflateSync(bytes);
      return new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength);
    }
    throw new Error(`No ${format} decompressor available`);
  }

  async function sha256Hex(bytes) {
    if (typeof crypto !== "undefined" && crypto.subtle) {
      const digest = await crypto.subtle.digest("SHA-256", bytes);
      return bytesToHex(new Uint8Array(digest));
    }
    if (typeof require === "function") {
      const nodeCrypto = require("crypto");
      return nodeCrypto.createHash("sha256").update(bytes).digest("hex");
    }
    throw new Error("No SHA-256 implementation available");
  }

  function sanitizeRelPath(rawPath, fallbackName) {
    let cleaned = String(rawPath || "").replace(/\\/g, "/").trim();
    if (cleaned.length >= 2 && cleaned[1] === ":" && /[A-Za-z]/.test(cleaned[0])) {
      cleaned = cleaned.slice(2);
    }
    const parts = cleaned.split("/").filter((p) => p && p !== "." && p !== "..");
    if (parts.length > 0) return parts.join("/");
    const safeName = String(fallbackName || "recovered_file").replace(/\\/g, "/").split("/").pop();
    return safeName || "recovered_file";
  }

  function extractTarEntries(tarBytes) {
    const files = [];
    let pos = 0;
    while (pos + 512 <= tarBytes.length) {
      let allZero = true;
      for (let i = 0; i < 512; i++) {
        if (tarBytes[pos + i] !== 0) { allZero = false; break; }
      }
      if (allZero) break;
      const nameRaw = textDecoder.decode(tarBytes.subarray(pos, pos + 100)).replace(/\0.*$/, "");
      const sizeOct = textDecoder.decode(tarBytes.subarray(pos + 124, pos + 136)).replace(/\0.*$/, "").trim();
      const typeFlag = tarBytes[pos + 156];
      const prefixRaw = textDecoder.decode(tarBytes.subarray(pos + 345, pos + 500)).replace(/\0.*$/, "");
      const size = parseInt(sizeOct || "0", 8) || 0;
      pos += 512;
      const fullName = prefixRaw ? `${prefixRaw}/${nameRaw}` : nameRaw;
      if ((typeFlag === 0 || typeFlag === 48) && fullName) {
        const clean = sanitizeRelPath(fullName, "file");
        files.push({ path: clean, data: tarBytes.slice(pos, pos + size) });
      }
      pos += Math.ceil(size / 512) * 512;
    }
    return files;
  }

  class LightBeamLiveSession {
    constructor() {
      this.reset();
    }

    reset() {
      this.tiles = new Map();             // `${tid}:${fIdx}` -> Map(tileIdx -> pkt)
      this.reconstructed = new Map();     // `${tid}:${fIdx}` -> FrameBlock
      this.transfers = new Map();         // tid -> { totalFrames, frames: Map(fIdx -> fb) }
      this.sourceByBatch = new Map();     // batchId -> Map(batchFrameIndex -> fb)
      this.repairsByStripe = new Map();   // `${batchId}:${stripeId}` -> Map(repairIdx -> rb)
      this.repairKeys = new Set();        // `${tid}:${fIdx}`
      this.recoveredViaRepair = new Map();// batchId -> Set(batchFrameIndex)
      this.batchTotals = new Map();       // batchId -> totalSourceFrames
      this.tilesAccepted = 0;
      this.tilesRejected = 0;
    }

    _registerSource(fb, viaRepair) {
      const m = fb.metadata;
      const key = `${m.transferId}:${m.frameIndex}`;
      if (this.reconstructed.has(key)) return false;
      this.reconstructed.set(key, fb);

      let tr = this.transfers.get(m.transferId);
      if (!tr) {
        tr = { totalFrames: m.totalFrames, frames: new Map() };
        this.transfers.set(m.transferId, tr);
      }
      tr.frames.set(m.frameIndex, fb);

      let bMap = this.sourceByBatch.get(m.batchId);
      if (!bMap) {
        bMap = new Map();
        this.sourceByBatch.set(m.batchId, bMap);
      }
      bMap.set(m.batchFrameIndex, fb);

      const prevTot = this.batchTotals.get(m.batchId) || 0;
      if (m.batchTotalFrames > prevTot) this.batchTotals.set(m.batchId, m.batchTotalFrames);

      if (viaRepair) {
        let rSet = this.recoveredViaRepair.get(m.batchId);
        if (!rSet) { rSet = new Set(); this.recoveredViaRepair.set(m.batchId, rSet); }
        rSet.add(m.batchFrameIndex);
      }
      return true;
    }

    _registerRepair(key, rb) {
      this.repairKeys.add(key);
      const sKey = `${rb.batchId}:${rb.stripeId}`;
      let rMap = this.repairsByStripe.get(sKey);
      if (!rMap) { rMap = new Map(); this.repairsByStripe.set(sKey, rMap); }
      rMap.set(rb.repairIndex, rb);
      const prevTot = this.batchTotals.get(rb.batchId) || 0;
      if (rb.batchTotalSource > prevTot) this.batchTotals.set(rb.batchId, rb.batchTotalSource);
    }

    _solveStripes(batchId) {
      const recovered = [];
      const srcMap = this.sourceByBatch.get(batchId) || new Map();

      for (const [sKey, repMap] of this.repairsByStripe.entries()) {
        if (!sKey.startsWith(`${batchId}:`) || repMap.size === 0) continue;
        const sample = repMap.values().next().value;
        const start = sample.stripeStart;
        const k = sample.stripeDataCount;
        const p = sample.stripeParityCount;
        const payloadLen = sample.payload.length;

        const presentSrc = new Map();
        for (let offset = 0; offset < k; offset++) {
          const fb = srcMap.get(start + offset);
          if (fb) presentSrc.set(offset, fb);
        }
        if (presentSrc.size >= k) continue;
        if (presentSrc.size + repMap.size < k) continue;

        const shards = new Map();
        let ok = true;
        for (const [offset, fb] of presentSrc.entries()) {
          if (!fb.rawBlock || fb.rawBlock.length > payloadLen) { ok = false; break; }
          const padded = new Uint8Array(payloadLen);
          padded.set(fb.rawBlock, 0);
          shards.set(offset, padded);
        }
        if (!ok) continue;
        for (const [rIdx, rb] of repMap.entries()) {
          if (rb.payload.length === payloadLen) shards.set(k + rIdx, rb.payload);
        }
        if (shards.size < k) continue;

        let solved;
        try {
          solved = decodeShards(shards, k, p, payloadLen);
        } catch (_) {
          continue;
        }
        for (let offset = 0; offset < k; offset++) {
          if (presentSrc.has(offset)) continue;
          try {
            const fb = unpackFrameBlock(solved[offset]);
            if (this._registerSource(fb, true)) recovered.push(fb);
          } catch (_) {
            continue;
          }
        }
      }
      return recovered;
    }

    ingestQrTexts(texts) {
      const touchedKeys = new Set();
      const touchedBatches = new Set();
      let validTiles = 0;
      let newTiles = 0;
      const newlyRecovered = [];

      for (const txt of texts) {
        if (!txt) continue;
        let pkt;
        try {
          pkt = unpackTile(b45decode(txt.trim()));
        } catch (_) {
          this.tilesRejected++;
          continue;
        }
        validTiles++;
        this.tilesAccepted++;
        const key = `${pkt.transferId}:${pkt.frameIndex}`;
        let tMap = this.tiles.get(key);
        if (!tMap) { tMap = new Map(); this.tiles.set(key, tMap); }
        if (!tMap.has(pkt.tileIndex)) {
          tMap.set(pkt.tileIndex, pkt);
          newTiles++;
          touchedKeys.add(key);
        }
      }

      for (const key of touchedKeys) {
        if (this.reconstructed.has(key) || this.repairKeys.has(key)) continue;
        const tMap = this.tiles.get(key);
        const sample = tMap.values().next().value;
        if (tMap.size < sample.dataTiles) continue;
        try {
          const obj = reconstructPayloadFromTiles(tMap);
          if (obj.kind === "repair") {
            this._registerRepair(key, obj);
            touchedBatches.add(obj.batchId);
          } else if (this._registerSource(obj, false)) {
            newlyRecovered.push(obj);
            touchedBatches.add(obj.metadata.batchId);
          }
        } catch (_) {
          // Wait for additional tiles
        }
      }

      for (const bid of touchedBatches) {
        const repaired = this._solveStripes(bid);
        for (const fb of repaired) newlyRecovered.push(fb);
      }

      return { validTiles, newTiles, newlyRecovered, summary: this.getSummary() };
    }

    getSummary() {
      const batches = [];
      let totalSource = 0;
      let capturedSource = 0;
      let totalRepairs = 0;
      let totalRepaired = 0;

      for (const [bid, total] of this.batchTotals.entries()) {
        const bMap = this.sourceByBatch.get(bid) || new Map();
        const captured = [];
        const missing = [];
        for (let i = 0; i < total; i++) {
          if (bMap.has(i)) captured.push(i + 1);
          else missing.push(i + 1);
        }
        let repRecv = 0;
        for (const [sKey, rMap] of this.repairsByStripe.entries()) {
          if (sKey.startsWith(`${bid}:`)) repRecv += rMap.size;
        }
        const repUsed = (this.recoveredViaRepair.get(bid) || new Set()).size;
        const complete = missing.length === 0 && total > 0;
        batches.push({
          batchId: hex32(bid),
          totalFrames: total,
          capturedCount: captured.length,
          capturedFrames: captured,
          missingFrames: missing,
          repairFramesReceived: repRecv,
          recoveredViaRepair: repUsed,
          complete,
        });
        totalSource += total;
        capturedSource += captured.length;
        totalRepairs += repRecv;
        totalRepaired += repUsed;
      }

      let allTransfersComplete = this.transfers.size > 0;
      for (const tr of this.transfers.values()) {
        if (tr.frames.size < tr.totalFrames) { allTransfersComplete = false; break; }
      }
      const isComplete =
        batches.length > 0 &&
        batches.every((b) => b.complete) &&
        allTransfersComplete;

      return {
        batches,
        totalSource,
        capturedSource,
        repairFramesReceived: totalRepairs,
        recoveredViaRepair: totalRepaired,
        transferCount: this.transfers.size,
        tilesAccepted: this.tilesAccepted,
        tilesRejected: this.tilesRejected,
        isComplete,
      };
    }

    async assembleFiles() {
      const files = [];
      for (const tr of this.transfers.values()) {
        if (tr.frames.size < tr.totalFrames) continue;
        const firstMeta = tr.frames.get(0).metadata;
        const stream = new Uint8Array(firstMeta.streamSize);
        let covered = 0;
        for (let i = 0; i < tr.totalFrames; i++) {
          const fb = tr.frames.get(i);
          if (!fb) throw new Error(`Missing frame ${i + 1}`);
          stream.set(fb.chunkData, fb.metadata.chunkOffset);
          covered += fb.chunkData.length;
        }
        if (covered !== firstMeta.streamSize) {
          throw new Error(`Stream size mismatch: ${covered} != ${firstMeta.streamSize}`);
        }
        const rawBytes =
          firstMeta.compression === 1
            ? await decompressBytes(stream, "deflate")
            : stream;
        if (rawBytes.length !== firstMeta.fileSize) {
          throw new Error(`File size mismatch: ${rawBytes.length} != ${firstMeta.fileSize}`);
        }
        const actualSha = await sha256Hex(rawBytes);
        if (actualSha !== firstMeta.fileSha256Hex) {
          throw new Error(`SHA-256 mismatch for ${firstMeta.filePath}`);
        }

        const relPath = sanitizeRelPath(firstMeta.filePath, firstMeta.fileName);
        if (relPath.endsWith(".lightbeam.tar.gz")) {
          const tarBytes = await decompressBytes(rawBytes, "gzip");
          const extracted = extractTarEntries(tarBytes);
          for (const ef of extracted) {
            files.push({ path: ef.path, data: ef.data, sha256: await sha256Hex(ef.data) });
          }
        } else {
          files.push({ path: relPath, data: rawBytes, sha256: actualSha });
        }
      }
      return files;
    }
  }

  return {
    b45decode,
    crc32,
    decodeShards,
    unpackTile,
    unpackFrameBlock,
    unpackRepairBlock,
    reconstructPayloadFromTiles,
    LightBeamLiveSession,
  };
});
