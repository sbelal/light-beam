package com.lightbeam.capture

import java.io.BufferedOutputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import java.util.zip.CRC32
import java.util.zip.GZIPInputStream
import java.util.zip.Inflater
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/**
 * Pure-JVM protocol, Base45, CRC-32, GF(256) Reed-Solomon erasure recovery,
 * and on-device SHA-256 verified file assembler for light-beam.
 *
 * Matches Python `light_beam.protocol` / `erasure` and JS `decoder_core.js` bit-for-bit:
 *   - 20-byte TilePacket ("LB" v1) with IEEE CRC-32
 *   - 79-byte LBF2 source frame block
 *   - 28-byte LBR1 inter-frame Reed-Solomon repair block
 *   - Intra-frame RS (e.g. 6+2 mono or 21+3 RGB color) and inter-frame stripe RS
 *   - zlib deflate + `.lightbeam.tar.gz` archive extraction + SHA-256 verification
 */
object LightBeamCore {
    private const val BASE45_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
    private const val TILE_HEADER_SIZE = 20
    private const val FRAME_HEADER_FIXED_SIZE = 79
    private const val REPAIR_HEADER_FIXED_SIZE = 28

    private val base45Map = IntArray(128) { -1 }.apply {
        for (i in BASE45_ALPHABET.indices) {
            this[BASE45_ALPHABET[i].code] = i
        }
    }

    // GF(256) tables (prim=0x11d, generator=2, fcr=0; matches Python reedsolo & decoder_core.js)
    private val gfExp = IntArray(512)
    private val gfLog = IntArray(256)

    init {
        var x = 1
        for (i in 0 until 255) {
            gfExp[i] = x
            gfLog[x] = i
            x = x shl 1
            if ((x and 0x100) != 0) x = x xor 0x11D
        }
        for (i in 255 until 512) {
            gfExp[i] = gfExp[i - 255]
        }
    }

    fun crc32(bytes: ByteArray, start: Int = 0, len: Int = bytes.size - start): Long {
        val c = CRC32()
        c.update(bytes, start, len)
        return c.value and 0xFFFFFFFFL
    }

    fun b45decode(text: String): ByteArray {
        val n = text.length
        if (n % 3 == 1) throw IllegalArgumentException("Invalid Base45 length")
        val outLen = (n / 3) * 2 + if (n % 3 == 2) 1 else 0
        val out = ByteArray(outLen)
        var o = 0
        var i = 0
        while (i + 2 < n) {
            val c0 = text[i].code
            val c1 = text[i + 1].code
            val c2 = text[i + 2].code
            val v0 = if (c0 < 128) base45Map[c0] else -1
            val v1 = if (c1 < 128) base45Map[c1] else -1
            val v2 = if (c2 < 128) base45Map[c2] else -1
            if (v0 < 0 || v1 < 0 || v2 < 0) throw IllegalArgumentException("Invalid Base45 character")
            val v = v0 + v1 * 45 + v2 * 2025
            if (v > 0xFFFF) throw IllegalArgumentException("Base45 triplet overflow")
            out[o++] = ((v ushr 8) and 0xFF).toByte()
            out[o++] = (v and 0xFF).toByte()
            i += 3
        }
        if (i < n) {
            val c0 = text[i].code
            val c1 = text[i + 1].code
            val v0 = if (c0 < 128) base45Map[c0] else -1
            val v1 = if (c1 < 128) base45Map[c1] else -1
            if (v0 < 0 || v1 < 0) throw IllegalArgumentException("Invalid Base45 character")
            val v = v0 + v1 * 45
            if (v > 0xFF) throw IllegalArgumentException("Base45 pair overflow")
            out[o++] = (v and 0xFF).toByte()
        }
        return out
    }

    fun b45encode(data: ByteArray): String {
        val sb = StringBuilder((data.size * 3 + 1) / 2)
        var i = 0
        while (i + 1 < data.size) {
            val v = ((data[i].toInt() and 0xFF) shl 8) or (data[i + 1].toInt() and 0xFF)
            val c = v % 45
            val d = (v / 45) % 45
            val e = v / 2025
            sb.append(BASE45_ALPHABET[c]).append(BASE45_ALPHABET[d]).append(BASE45_ALPHABET[e])
            i += 2
        }
        if (i < data.size) {
            val v = data[i].toInt() and 0xFF
            sb.append(BASE45_ALPHABET[v % 45]).append(BASE45_ALPHABET[v / 45])
        }
        return sb.toString()
    }

    private fun gfMul(a: Int, b: Int): Int =
        if (a == 0 || b == 0) 0 else gfExp[gfLog[a] + gfLog[b]]

    private fun gfInv(a: Int): Int {
        if (a == 0) throw ArithmeticException("GF(256) division by zero")
        return gfExp[255 - gfLog[a]]
    }

    private fun gfInvertMatrix(mat: Array<IntArray>): Array<IntArray> {
        val n = mat.size
        val aug = Array(n) { r ->
            IntArray(2 * n).also { row ->
                for (c in 0 until n) row[c] = mat[r][c]
                row[n + r] = 1
            }
        }
        for (col in 0 until n) {
            var pivot = -1
            for (r in col until n) {
                if (aug[r][col] != 0) {
                    pivot = r
                    break
                }
            }
            if (pivot < 0) throw IllegalStateException("Singular GF(256) erasure matrix")
            if (pivot != col) {
                val tmp = aug[col]
                aug[col] = aug[pivot]
                aug[pivot] = tmp
            }
            val invP = gfInv(aug[col][col])
            val pRow = aug[col]
            for (c in 0 until 2 * n) pRow[c] = gfMul(pRow[c], invP)
            for (r in 0 until n) {
                if (r == col) continue
                val factor = aug[r][col]
                if (factor == 0) continue
                val tRow = aug[r]
                for (c in 0 until 2 * n) {
                    tRow[c] = tRow[c] xor gfMul(factor, pRow[c])
                }
            }
        }
        return Array(n) { r -> aug[r].copyOfRange(n, 2 * n) }
    }

    fun decodeShards(
        presentMap: Map<Int, ByteArray>,
        dataCount: Int,
        parityCount: Int,
        shardLen: Int,
    ): List<ByteArray> {
        val total = dataCount + parityCount
        if (presentMap.size < dataCount) {
            throw IllegalArgumentException("Need at least $dataCount shards, got ${presentMap.size}")
        }
        var allData = true
        for (i in 0 until dataCount) {
            if (!presentMap.containsKey(i)) {
                allData = false
                break
            }
        }
        if (allData) {
            return List(dataCount) { i ->
                val s = presentMap.getValue(i)
                if (s.size != shardLen) throw IllegalArgumentException("Shard length mismatch")
                s
            }
        }

        val erasePos = mutableListOf<Int>()
        for (i in 0 until total) {
            if (!presentMap.containsKey(i)) erasePos.add(i)
        }
        val e = erasePos.size
        if (e > parityCount) {
            throw IllegalArgumentException("Too many erasures ($e) for $parityCount parity shards")
        }

        val mat = Array(e) { j ->
            IntArray(e) { r ->
                val exp = ((total - 1 - erasePos[r]) * j) % 255
                gfExp[exp]
            }
        }
        val invMat = gfInvertMatrix(mat)

        val presentIndices = IntArray(presentMap.size)
        val presentArrays = Array(presentMap.size) { ByteArray(0) }
        var pIdx = 0
        for ((idx, arr) in presentMap) {
            if (idx !in 0 until total || arr.size != shardLen) {
                throw IllegalArgumentException("Invalid shard index or length")
            }
            presentIndices[pIdx] = idx
            presentArrays[pIdx] = arr
            pIdx++
        }
        val pCount = presentIndices.size
        val weights = Array(e) { j ->
            IntArray(pCount) { pi ->
                val exp = ((total - 1 - presentIndices[pi]) * j) % 255
                gfExp[exp]
            }
        }

        val out = Array(dataCount) { ByteArray(0) }
        val neededDataIdx = mutableListOf<Int>()
        val neededEraseRow = mutableListOf<Int>()
        for (i in 0 until dataCount) {
            val existing = presentMap[i]
            if (existing != null) {
                out[i] = existing
            } else {
                out[i] = ByteArray(shardLen)
                neededDataIdx.add(i)
                neededEraseRow.add(erasePos.indexOf(i))
            }
        }

        val syn = IntArray(e)
        for (pos in 0 until shardLen) {
            for (j in 0 until e) {
                val wRow = weights[j]
                var s = 0
                for (pi in 0 until pCount) {
                    val v = presentArrays[pi][pos].toInt() and 0xFF
                    if (v != 0) s = s xor gfMul(v, wRow[pi])
                }
                syn[j] = s
            }
            for (m in neededDataIdx.indices) {
                val invRow = invMat[neededEraseRow[m]]
                var y = 0
                for (j in 0 until e) {
                    val sv = syn[j]
                    if (sv != 0) y = y xor gfMul(invRow[j], sv)
                }
                out[neededDataIdx[m]][pos] = y.toByte()
            }
        }
        return out.toList()
    }

    /** Systematic RS parity generator (used by unit tests to synthesize LBF2/LBR1 packets). */
    fun encodeShards(dataShards: List<ByteArray>, parityCount: Int): List<ByteArray> {
        val k = dataShards.size
        if (k < 1 || parityCount < 0 || k + parityCount > 255) {
            throw IllegalArgumentException("Invalid RS dimensions ($k, $parityCount)")
        }
        if (parityCount == 0) return dataShards
        val shardLen = dataShards[0].size
        // Build generator polynomial g(x) = prod_{i=0..p-1} (x - alpha^i)
        var gen = intArrayOf(1)
        for (i in 0 until parityCount) {
            val next = IntArray(gen.size + 1)
            val root = gfExp[i]
            for (j in gen.indices) {
                next[j] = next[j] xor gen[j]
                next[j + 1] = next[j + 1] xor gfMul(gen[j], root)
            }
            gen = next
        }
        val parity = Array(parityCount) { ByteArray(shardLen) }
        val rem = IntArray(parityCount)
        for (pos in 0 until shardLen) {
            rem.fill(0)
            for (s in 0 until k) {
                val feedback = (dataShards[s][pos].toInt() and 0xFF) xor rem[0]
                for (j in 0 until parityCount - 1) {
                    rem[j] = rem[j + 1] xor gfMul(gen[j + 1], feedback)
                }
                rem[parityCount - 1] = gfMul(gen[parityCount], feedback)
            }
            for (j in 0 until parityCount) {
                parity[j][pos] = rem[j].toByte()
            }
        }
        return dataShards + parity.toList()
    }

    data class TilePacket(
        val version: Int,
        val transferId: Long,
        val frameIndex: Int,
        val totalFrames: Int,
        val tileIndex: Int,
        val dataTiles: Int,
        val parityTiles: Int,
        val shardLen: Int,
        val shard: ByteArray,
    )

    data class FrameMetadata(
        val transferId: Long,
        val frameIndex: Int,
        val totalFrames: Int,
        val fileName: String,
        val filePath: String,
        val fileSize: Long,
        val fileSha256Hex: String,
        val compression: Int,
        val streamSize: Int,
        val chunkOffset: Int,
        val chunkLen: Int,
        val batchId: Long,
        val batchFrameIndex: Int,
        val batchTotalFrames: Int,
    )

    sealed class DecodedBlock {
        data class SourceFrame(
            val metadata: FrameMetadata,
            val chunkData: ByteArray,
            val rawBlock: ByteArray,
        ) : DecodedBlock()

        data class RepairFrame(
            val batchId: Long,
            val batchTotalSource: Int,
            val stripeId: Int,
            val stripeStart: Int,
            val stripeDataCount: Int,
            val stripeParityCount: Int,
            val repairIndex: Int,
            val payload: ByteArray,
        ) : DecodedBlock()
    }

    data class BatchSummary(
        val batchIdHex: String,
        val totalFrames: Int,
        val capturedCount: Int,
        val missingFrames: List<Int>,
        val repairFramesReceived: Int,
        val recoveredViaRepair: Int,
        val complete: Boolean,
    )

    data class SessionSummary(
        val batches: List<BatchSummary>,
        val totalSource: Int,
        val capturedSource: Int,
        val repairFramesReceived: Int,
        val recoveredViaRepair: Int,
        val transferCount: Int,
        val tilesAccepted: Int,
        val tilesRejected: Int,
        val isComplete: Boolean,
    )

    data class IngestResult(
        val validTiles: Int,
        val newTiles: Int,
        val newlyRecoveredCount: Int,
        val summary: SessionSummary,
    )

    data class AssembledFile(
        val path: String,
        val data: ByteArray,
        val sha256Hex: String,
    )

    fun hex32(n: Long): String = String.format("%08X", n and 0xFFFFFFFFL)

    fun bytesToHex(bytes: ByteArray): String {
        val sb = StringBuilder(bytes.size * 2)
        for (b in bytes) sb.append(String.format("%02x", b.toInt() and 0xFF))
        return sb.toString()
    }

    fun sha256Bytes(bytes: ByteArray): ByteArray =
        MessageDigest.getInstance("SHA-256").digest(bytes)

    fun sha256Hex(bytes: ByteArray): String = bytesToHex(sha256Bytes(bytes))

    fun unpackTile(raw: ByteArray): TilePacket {
        if (raw.size < TILE_HEADER_SIZE) throw IllegalArgumentException("Tile too short")
        if (raw[0] != 0x4C.toByte() || raw[1] != 0x42.toByte()) {
            throw IllegalArgumentException("Invalid tile magic")
        }
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.BIG_ENDIAN)
        val version = bb.get(2).toInt() and 0xFF
        if (version != 1) throw IllegalArgumentException("Unsupported tile version $version")
        val transferId = bb.getInt(3).toLong() and 0xFFFFFFFFL
        val frameIndex = bb.getShort(7).toInt() and 0xFFFF
        val totalFrames = bb.getShort(9).toInt() and 0xFFFF
        val tileIndex = bb.get(11).toInt() and 0xFF
        val dataTiles = bb.get(12).toInt() and 0xFF
        val parityTiles = bb.get(13).toInt() and 0xFF
        val shardLen = bb.getShort(14).toInt() and 0xFFFF
        val expectedCrc = bb.getInt(16).toLong() and 0xFFFFFFFFL

        if (totalFrames < 1 || frameIndex >= totalFrames) {
            throw IllegalArgumentException("Invalid frame index")
        }
        if (dataTiles < 1 || tileIndex >= dataTiles + parityTiles) {
            throw IllegalArgumentException("Invalid tile index")
        }
        val shard = raw.copyOfRange(TILE_HEADER_SIZE, raw.size)
        if (shard.size != shardLen) throw IllegalArgumentException("Shard length mismatch")

        val crc = CRC32()
        crc.update(raw, 0, TILE_HEADER_SIZE - 4)
        crc.update(shard)
        if ((crc.value and 0xFFFFFFFFL) != expectedCrc) {
            throw IllegalArgumentException("Tile CRC mismatch")
        }

        return TilePacket(
            version = version,
            transferId = transferId,
            frameIndex = frameIndex,
            totalFrames = totalFrames,
            tileIndex = tileIndex,
            dataTiles = dataTiles,
            parityTiles = parityTiles,
            shardLen = shardLen,
            shard = shard,
        )
    }

    fun unpackFrameBlock(raw: ByteArray): DecodedBlock.SourceFrame {
        if (raw.size < FRAME_HEADER_FIXED_SIZE) throw IllegalArgumentException("Frame block too short")
        if (raw[0] != 0x4C.toByte() || raw[1] != 0x42.toByte() ||
            raw[2] != 0x46.toByte() || raw[3] != 0x32.toByte()
        ) {
            throw IllegalArgumentException("Invalid LBF2 magic")
        }
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.BIG_ENDIAN)
        val transferId = bb.getInt(4).toLong() and 0xFFFFFFFFL
        val frameIndex = bb.getShort(8).toInt() and 0xFFFF
        val totalFrames = bb.getShort(10).toInt() and 0xFFFF
        val fileSize = bb.getLong(12)
        val fileShaHex = bytesToHex(raw.copyOfRange(20, 52))
        val compression = bb.get(52).toInt() and 0xFF
        val streamSize = bb.getInt(53)
        val chunkOffset = bb.getInt(57)
        val chunkLen = bb.getShort(61).toInt() and 0xFFFF
        val nameLen = bb.getShort(63).toInt() and 0xFFFF
        val pathLen = bb.getShort(65).toInt() and 0xFFFF
        val batchId = bb.getInt(67).toLong() and 0xFFFFFFFFL
        val batchFrameIndex = bb.getInt(71)
        val batchTotalFrames = bb.getInt(75)

        if (totalFrames < 1 || frameIndex >= totalFrames) {
            throw IllegalArgumentException("Invalid embedded frame index")
        }
        if (batchTotalFrames < 1 || batchFrameIndex !in 0 until batchTotalFrames) {
            throw IllegalArgumentException("Invalid batch index")
        }
        if (compression != 0 && compression != 1) {
            throw IllegalArgumentException("Unsupported compression $compression")
        }
        val needed = FRAME_HEADER_FIXED_SIZE + nameLen + pathLen + chunkLen
        if (raw.size < needed) throw IllegalArgumentException("Frame block truncated")

        var pos = FRAME_HEADER_FIXED_SIZE
        val fileName = String(raw, pos, nameLen, Charsets.UTF_8)
        pos += nameLen
        val filePath = String(raw, pos, pathLen, Charsets.UTF_8)
        pos += pathLen
        val chunkData = raw.copyOfRange(pos, pos + chunkLen)

        return DecodedBlock.SourceFrame(
            metadata = FrameMetadata(
                transferId = transferId,
                frameIndex = frameIndex,
                totalFrames = totalFrames,
                fileName = fileName,
                filePath = filePath,
                fileSize = fileSize,
                fileSha256Hex = fileShaHex,
                compression = compression,
                streamSize = streamSize,
                chunkOffset = chunkOffset,
                chunkLen = chunkLen,
                batchId = batchId,
                batchFrameIndex = batchFrameIndex,
                batchTotalFrames = batchTotalFrames,
            ),
            chunkData = chunkData,
            rawBlock = raw.copyOfRange(0, needed),
        )
    }

    fun unpackRepairBlock(raw: ByteArray): DecodedBlock.RepairFrame {
        if (raw.size < REPAIR_HEADER_FIXED_SIZE) throw IllegalArgumentException("Repair block too short")
        if (raw[0] != 0x4C.toByte() || raw[1] != 0x42.toByte() ||
            raw[2] != 0x52.toByte() || raw[3] != 0x31.toByte()
        ) {
            throw IllegalArgumentException("Invalid LBR1 magic")
        }
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.BIG_ENDIAN)
        val batchId = bb.getInt(4).toLong() and 0xFFFFFFFFL
        val batchTotalSource = bb.getInt(8)
        val stripeId = bb.getShort(12).toInt() and 0xFFFF
        val stripeStart = bb.getInt(14)
        val stripeDataCount = bb.getShort(18).toInt() and 0xFFFF
        val stripeParityCount = bb.getShort(20).toInt() and 0xFFFF
        val repairIndex = bb.getShort(22).toInt() and 0xFFFF
        val payloadLen = bb.getShort(24).toInt() and 0xFFFF

        if (stripeDataCount < 1 || stripeParityCount < 1 || stripeDataCount + stripeParityCount > 255) {
            throw IllegalArgumentException("Invalid LBR1 stripe dimensions")
        }
        if (repairIndex >= stripeParityCount) throw IllegalArgumentException("Invalid LBR1 repair index")
        val needed = REPAIR_HEADER_FIXED_SIZE + payloadLen
        if (raw.size < needed) throw IllegalArgumentException("LBR1 truncated")

        return DecodedBlock.RepairFrame(
            batchId = batchId,
            batchTotalSource = batchTotalSource,
            stripeId = stripeId,
            stripeStart = stripeStart,
            stripeDataCount = stripeDataCount,
            stripeParityCount = stripeParityCount,
            repairIndex = repairIndex,
            payload = raw.copyOfRange(REPAIR_HEADER_FIXED_SIZE, needed),
        )
    }

    fun reconstructPayloadFromTiles(tileMap: Map<Int, TilePacket>): DecodedBlock {
        val sample = tileMap.values.first()
        val present = HashMap<Int, ByteArray>(tileMap.size)
        for ((idx, pkt) in tileMap) present[idx] = pkt.shard
        val dataShards = decodeShards(present, sample.dataTiles, sample.parityTiles, sample.shardLen)
        val totalLen = dataShards.sumOf { it.size }
        val raw = ByteArray(totalLen)
        var off = 0
        for (s in dataShards) {
            System.arraycopy(s, 0, raw, off, s.size)
            off += s.size
        }
        return if (raw.size >= 4 && raw[0] == 0x4C.toByte() && raw[1] == 0x42.toByte() &&
            raw[2] == 0x52.toByte() && raw[3] == 0x31.toByte()
        ) {
            unpackRepairBlock(raw)
        } else {
            unpackFrameBlock(raw)
        }
    }

    private fun inflateZlib(bytes: ByteArray): ByteArray {
        val inflater = Inflater()
        try {
            inflater.setInput(bytes)
            val out = ByteArrayOutputStream(bytes.size * 2)
            val buf = ByteArray(8192)
            while (!inflater.finished()) {
                val count = inflater.inflate(buf)
                if (count > 0) {
                    out.write(buf, 0, count)
                } else if (inflater.needsInput() || inflater.needsDictionary()) {
                    break
                }
            }
            return out.toByteArray()
        } finally {
            inflater.end()
        }
    }

    private fun gunzip(bytes: ByteArray): ByteArray =
        GZIPInputStream(ByteArrayInputStream(bytes)).use { it.readBytes() }

    fun sanitizeRelPath(rawPath: String?, fallbackName: String?): String {
        var cleaned = (rawPath ?: "").replace('\\', '/').trim()
        if (cleaned.length >= 2 && cleaned[1] == ':' && cleaned[0].isLetter()) {
            cleaned = cleaned.substring(2)
        }
        val parts = cleaned.split('/').filter { it.isNotEmpty() && it != "." && it != ".." }
        if (parts.isNotEmpty()) return parts.joinToString("/")
        val safeName = (fallbackName ?: "recovered_file").replace('\\', '/').substringAfterLast('/')
        return safeName.ifEmpty { "recovered_file" }
    }

    private fun extractTarEntries(tarBytes: ByteArray): List<Pair<String, ByteArray>> {
        val files = mutableListOf<Pair<String, ByteArray>>()
        var pos = 0
        while (pos + 512 <= tarBytes.size) {
            var allZero = true
            for (i in 0 until 512) {
                if (tarBytes[pos + i] != 0.toByte()) {
                    allZero = false
                    break
                }
            }
            if (allZero) break
            val nameRaw = String(tarBytes, pos, 100, Charsets.UTF_8).substringBefore('\u0000')
            val sizeOct = String(tarBytes, pos + 124, 12, Charsets.UTF_8).substringBefore('\u0000').trim()
            val typeFlag = tarBytes[pos + 156].toInt() and 0xFF
            val prefixRaw = String(tarBytes, pos + 345, 155, Charsets.UTF_8).substringBefore('\u0000')
            val size = sizeOct.toIntOrNull(8) ?: 0
            pos += 512
            val fullName = if (prefixRaw.isNotEmpty()) "$prefixRaw/$nameRaw" else nameRaw
            if ((typeFlag == 0 || typeFlag == 48) && fullName.isNotEmpty() && pos + size <= tarBytes.size) {
                files.add(sanitizeRelPath(fullName, "file") to tarBytes.copyOfRange(pos, pos + size))
            }
            pos += ((size + 511) / 512) * 512
        }
        return files
    }

    fun writeVerifiedZip(files: List<AssembledFile>, outputZip: File): File {
        require(files.isNotEmpty()) { "No verified files to export" }
        outputZip.parentFile?.mkdirs()
        ZipOutputStream(BufferedOutputStream(FileOutputStream(outputZip))).use { zos ->
            val used = HashSet<String>()
            for (af in files) {
                var name = af.path
                var suffix = 1
                while (!used.add(name)) {
                    name = "${af.path}.$suffix"
                    suffix++
                }
                val entry = ZipEntry(name)
                zos.putNextEntry(entry)
                zos.write(af.data)
                zos.closeEntry()
            }
        }
        return outputZip
    }

    /**
     * Thread-safe live decoding session tracking incoming QR tiles across frames,
     * applying intra-frame and inter-frame Reed-Solomon recovery, and assembling
     * SHA-256 verified output files directly on device.
     */
    class LightBeamLiveSession {
        private data class TransferState(
            val totalFrames: Int,
            val frames: MutableMap<Int, DecodedBlock.SourceFrame> = HashMap(),
        )

        private val tiles = HashMap<String, MutableMap<Int, TilePacket>>()
        private val reconstructed = HashMap<String, DecodedBlock.SourceFrame>()
        private val transfers = HashMap<Long, TransferState>()
        private val sourceByBatch = HashMap<Long, MutableMap<Int, DecodedBlock.SourceFrame>>()
        private val repairsByStripe = HashMap<String, MutableMap<Int, DecodedBlock.RepairFrame>>()
        private val repairKeys = HashSet<String>()
        private val recoveredViaRepair = HashMap<Long, MutableSet<Int>>()
        private val batchTotals = HashMap<Long, Int>()

        private var tilesAccepted = 0
        private var tilesRejected = 0

        @Synchronized
        fun reset() {
            tiles.clear()
            reconstructed.clear()
            transfers.clear()
            sourceByBatch.clear()
            repairsByStripe.clear()
            repairKeys.clear()
            recoveredViaRepair.clear()
            batchTotals.clear()
            tilesAccepted = 0
            tilesRejected = 0
        }

        private fun registerSource(fb: DecodedBlock.SourceFrame, viaRepair: Boolean): Boolean {
            val m = fb.metadata
            val key = "${m.transferId}:${m.frameIndex}"
            if (reconstructed.containsKey(key)) return false
            reconstructed[key] = fb

            val tr = transfers.getOrPut(m.transferId) { TransferState(m.totalFrames) }
            tr.frames[m.frameIndex] = fb

            val bMap = sourceByBatch.getOrPut(m.batchId) { HashMap() }
            bMap[m.batchFrameIndex] = fb

            val prevTot = batchTotals[m.batchId] ?: 0
            if (m.batchTotalFrames > prevTot) batchTotals[m.batchId] = m.batchTotalFrames

            if (viaRepair) {
                recoveredViaRepair.getOrPut(m.batchId) { HashSet() }.add(m.batchFrameIndex)
            }
            return true
        }

        private fun registerRepair(key: String, rb: DecodedBlock.RepairFrame) {
            repairKeys.add(key)
            val sKey = "${rb.batchId}:${rb.stripeId}"
            repairsByStripe.getOrPut(sKey) { HashMap() }[rb.repairIndex] = rb
            val prevTot = batchTotals[rb.batchId] ?: 0
            if (rb.batchTotalSource > prevTot) batchTotals[rb.batchId] = rb.batchTotalSource
        }

        private fun solveStripes(batchId: Long): List<DecodedBlock.SourceFrame> {
            val recovered = mutableListOf<DecodedBlock.SourceFrame>()
            val srcMap = sourceByBatch[batchId] ?: emptyMap()
            val prefix = "$batchId:"

            for ((sKey, repMap) in repairsByStripe) {
                if (!sKey.startsWith(prefix) || repMap.isEmpty()) continue
                val sample = repMap.values.first()
                val start = sample.stripeStart
                val k = sample.stripeDataCount
                val p = sample.stripeParityCount
                val payloadLen = sample.payload.size

                val presentSrc = HashMap<Int, DecodedBlock.SourceFrame>()
                for (offset in 0 until k) {
                    val fb = srcMap[start + offset]
                    if (fb != null) presentSrc[offset] = fb
                }
                if (presentSrc.size >= k) continue
                if (presentSrc.size + repMap.size < k) continue

                val shards = HashMap<Int, ByteArray>()
                var ok = true
                for ((offset, fb) in presentSrc) {
                    if (fb.rawBlock.size > payloadLen) {
                        ok = false
                        break
                    }
                    val padded = ByteArray(payloadLen)
                    System.arraycopy(fb.rawBlock, 0, padded, 0, fb.rawBlock.size)
                    shards[offset] = padded
                }
                if (!ok) continue
                for ((rIdx, rb) in repMap) {
                    if (rb.payload.size == payloadLen) shards[k + rIdx] = rb.payload
                }
                if (shards.size < k) continue

                val solved = try {
                    decodeShards(shards, k, p, payloadLen)
                } catch (_: Exception) {
                    continue
                }
                for (offset in 0 until k) {
                    if (presentSrc.containsKey(offset)) continue
                    try {
                        val fb = unpackFrameBlock(solved[offset])
                        if (registerSource(fb, viaRepair = true)) recovered.add(fb)
                    } catch (_: Exception) {
                        continue
                    }
                }
            }
            return recovered
        }

        @Synchronized
        fun ingestQrTexts(texts: List<String>): IngestResult {
            val touchedKeys = HashSet<String>()
            val touchedBatches = HashSet<Long>()
            var validTiles = 0
            var newTiles = 0
            var newlyRecovered = 0

            for (txt in texts) {
                val trimmed = txt.trim()
                if (trimmed.isEmpty()) continue
                val pkt = try {
                    unpackTile(b45decode(trimmed))
                } catch (_: Exception) {
                    tilesRejected++
                    continue
                }
                validTiles++
                tilesAccepted++
                val key = "${pkt.transferId}:${pkt.frameIndex}"
                val tMap = tiles.getOrPut(key) { HashMap() }
                if (!tMap.containsKey(pkt.tileIndex)) {
                    tMap[pkt.tileIndex] = pkt
                    newTiles++
                    touchedKeys.add(key)
                }
            }

            for (key in touchedKeys) {
                if (reconstructed.containsKey(key) || repairKeys.contains(key)) continue
                val tMap = tiles[key] ?: continue
                val sample = tMap.values.firstOrNull() ?: continue
                if (tMap.size < sample.dataTiles) continue
                try {
                    when (val obj = reconstructPayloadFromTiles(tMap)) {
                        is DecodedBlock.RepairFrame -> {
                            registerRepair(key, obj)
                            touchedBatches.add(obj.batchId)
                        }
                        is DecodedBlock.SourceFrame -> {
                            if (registerSource(obj, viaRepair = false)) {
                                newlyRecovered++
                                touchedBatches.add(obj.metadata.batchId)
                            }
                        }
                    }
                } catch (_: Exception) {
                    // Wait for additional tiles
                }
            }

            for (bid in touchedBatches) {
                newlyRecovered += solveStripes(bid).size
            }

            return IngestResult(
                validTiles = validTiles,
                newTiles = newTiles,
                newlyRecoveredCount = newlyRecovered,
                summary = getSummary(),
            )
        }

        @Synchronized
        fun getSummary(): SessionSummary {
            val batches = mutableListOf<BatchSummary>()
            var totalSource = 0
            var capturedSource = 0
            var totalRepairs = 0
            var totalRepaired = 0

            for ((bid, total) in batchTotals) {
                val bMap = sourceByBatch[bid] ?: emptyMap()
                val missing = mutableListOf<Int>()
                var captured = 0
                for (i in 0 until total) {
                    if (bMap.containsKey(i)) captured++ else missing.add(i + 1)
                }
                var repRecv = 0
                val prefix = "$bid:"
                for ((sKey, rMap) in repairsByStripe) {
                    if (sKey.startsWith(prefix)) repRecv += rMap.size
                }
                val repUsed = recoveredViaRepair[bid]?.size ?: 0
                val complete = missing.isEmpty() && total > 0
                batches.add(
                    BatchSummary(
                        batchIdHex = hex32(bid),
                        totalFrames = total,
                        capturedCount = captured,
                        missingFrames = missing,
                        repairFramesReceived = repRecv,
                        recoveredViaRepair = repUsed,
                        complete = complete,
                    )
                )
                totalSource += total
                capturedSource += captured
                totalRepairs += repRecv
                totalRepaired += repUsed
            }

            val allTransfersComplete = transfers.isNotEmpty() &&
                transfers.values.all { it.frames.size >= it.totalFrames }
            val isComplete = batches.isNotEmpty() &&
                batches.all { it.complete } &&
                allTransfersComplete

            return SessionSummary(
                batches = batches,
                totalSource = totalSource,
                capturedSource = capturedSource,
                repairFramesReceived = totalRepairs,
                recoveredViaRepair = totalRepaired,
                transferCount = transfers.size,
                tilesAccepted = tilesAccepted,
                tilesRejected = tilesRejected,
                isComplete = isComplete,
            )
        }

        @Synchronized
        fun assembleFiles(): List<AssembledFile> {
            val files = mutableListOf<AssembledFile>()
            for (tr in transfers.values) {
                if (tr.frames.size < tr.totalFrames) continue
                val firstMeta = tr.frames[0]?.metadata ?: continue
                val stream = ByteArray(firstMeta.streamSize)
                var covered = 0
                for (i in 0 until tr.totalFrames) {
                    val fb = tr.frames[i] ?: throw IllegalStateException("Missing frame ${i + 1}")
                    System.arraycopy(fb.chunkData, 0, stream, fb.metadata.chunkOffset, fb.chunkData.size)
                    covered += fb.chunkData.size
                }
                if (covered != firstMeta.streamSize) {
                    throw IllegalStateException("Stream size mismatch: $covered != ${firstMeta.streamSize}")
                }
                val rawBytes = if (firstMeta.compression == 1) inflateZlib(stream) else stream
                if (rawBytes.size.toLong() != firstMeta.fileSize) {
                    throw IllegalStateException("File size mismatch: ${rawBytes.size} != ${firstMeta.fileSize}")
                }
                val actualSha = sha256Hex(rawBytes)
                if (actualSha != firstMeta.fileSha256Hex) {
                    throw IllegalStateException("SHA-256 mismatch for ${firstMeta.filePath}")
                }

                val relPath = sanitizeRelPath(firstMeta.filePath, firstMeta.fileName)
                if (relPath.endsWith(".lightbeam.tar.gz")) {
                    val tarBytes = gunzip(rawBytes)
                    for ((epath, edata) in extractTarEntries(tarBytes)) {
                        files.add(AssembledFile(epath, edata, sha256Hex(edata)))
                    }
                } else {
                    files.add(AssembledFile(relPath, rawBytes, actualSha))
                }
            }
            return files
        }
    }
}
