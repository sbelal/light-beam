package com.lightbeam.capture

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.zip.Deflater

class LightBeamCoreTest {

    private fun packTile(
        transferId: Long,
        frameIndex: Int,
        totalFrames: Int,
        tileIndex: Int,
        dataTiles: Int,
        parityTiles: Int,
        shard: ByteArray,
    ): String {
        val raw = ByteArray(20 + shard.size)
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.BIG_ENDIAN)
        bb.put(0, 0x4C.toByte())
        bb.put(1, 0x42.toByte())
        bb.put(2, 1.toByte())
        bb.putInt(3, transferId.toInt())
        bb.putShort(7, frameIndex.toShort())
        bb.putShort(9, totalFrames.toShort())
        bb.put(11, tileIndex.toByte())
        bb.put(12, dataTiles.toByte())
        bb.put(13, parityTiles.toByte())
        bb.putShort(14, shard.size.toShort())
        System.arraycopy(shard, 0, raw, 20, shard.size)
        val headerPrefix = raw.copyOfRange(0, 16)
        val crcInput = ByteArray(headerPrefix.size + shard.size)
        System.arraycopy(headerPrefix, 0, crcInput, 0, headerPrefix.size)
        System.arraycopy(shard, 0, crcInput, headerPrefix.size, shard.size)
        bb.putInt(16, LightBeamCore.crc32(crcInput).toInt())
        return LightBeamCore.b45encode(raw)
    }

    private fun buildLbf2Block(
        transferId: Long,
        frameIndex: Int,
        totalFrames: Int,
        fileName: String,
        filePath: String,
        fullFileBytes: ByteArray,
        compressedStream: ByteArray,
        chunkOffset: Int,
        chunkData: ByteArray,
        batchId: Long,
        batchFrameIndex: Int,
        batchTotalFrames: Int,
    ): ByteArray {
        val nameBytes = fileName.toByteArray(Charsets.UTF_8)
        val pathBytes = filePath.toByteArray(Charsets.UTF_8)
        val sha = LightBeamCore.sha256Bytes(fullFileBytes)
        val total = 79 + nameBytes.size + pathBytes.size + chunkData.size
        val out = ByteArray(total)
        val bb = ByteBuffer.wrap(out).order(ByteOrder.BIG_ENDIAN)
        bb.put(0, 'L'.code.toByte())
        bb.put(1, 'B'.code.toByte())
        bb.put(2, 'F'.code.toByte())
        bb.put(3, '2'.code.toByte())
        bb.putInt(4, transferId.toInt())
        bb.putShort(8, frameIndex.toShort())
        bb.putShort(10, totalFrames.toShort())
        bb.putLong(12, fullFileBytes.size.toLong())
        System.arraycopy(sha, 0, out, 20, 32)
        bb.put(52, 1.toByte()) // zlib compressed
        bb.putInt(53, compressedStream.size)
        bb.putInt(57, chunkOffset)
        bb.putShort(61, chunkData.size.toShort())
        bb.putShort(63, nameBytes.size.toShort())
        bb.putShort(65, pathBytes.size.toShort())
        bb.putInt(67, batchId.toInt())
        bb.putInt(71, batchFrameIndex)
        bb.putInt(75, batchTotalFrames)
        var pos = 79
        System.arraycopy(nameBytes, 0, out, pos, nameBytes.size); pos += nameBytes.size
        System.arraycopy(pathBytes, 0, out, pos, pathBytes.size); pos += pathBytes.size
        System.arraycopy(chunkData, 0, out, pos, chunkData.size)
        return out
    }

    private fun buildLbr1Block(
        batchId: Long,
        batchTotalSource: Int,
        stripeId: Int,
        stripeStart: Int,
        stripeDataCount: Int,
        stripeParityCount: Int,
        repairIndex: Int,
        payload: ByteArray,
    ): ByteArray {
        val out = ByteArray(28 + payload.size)
        val bb = ByteBuffer.wrap(out).order(ByteOrder.BIG_ENDIAN)
        bb.put(0, 'L'.code.toByte())
        bb.put(1, 'B'.code.toByte())
        bb.put(2, 'R'.code.toByte())
        bb.put(3, '1'.code.toByte())
        bb.putInt(4, batchId.toInt())
        bb.putInt(8, batchTotalSource)
        bb.putShort(12, stripeId.toShort())
        bb.putInt(14, stripeStart)
        bb.putShort(18, stripeDataCount.toShort())
        bb.putShort(20, stripeParityCount.toShort())
        bb.putShort(22, repairIndex.toShort())
        bb.putShort(24, payload.size.toShort())
        System.arraycopy(payload, 0, out, 28, payload.size)
        return out
    }

    private fun deflate(data: ByteArray): ByteArray {
        val def = Deflater()
        def.setInput(data)
        def.finish()
        val out = ByteArrayOutputStream()
        val buf = ByteArray(4096)
        while (!def.finished()) {
            val n = def.deflate(buf)
            if (n > 0) out.write(buf, 0, n)
        }
        def.end()
        return out.toByteArray()
    }

    private fun tileize(
        block: ByteArray,
        transferId: Long,
        frameIndex: Int,
        totalFrames: Int,
        dataTiles: Int,
        parityTiles: Int,
    ): List<String> {
        val shardLen = (block.size + dataTiles - 1) / dataTiles
        val dataShards = List(dataTiles) { i ->
            val shard = ByteArray(shardLen)
            val start = i * shardLen
            val copyLen = minOf(shardLen, maxOf(0, block.size - start))
            if (copyLen > 0) System.arraycopy(block, start, shard, 0, copyLen)
            shard
        }
        val allShards = LightBeamCore.encodeShards(dataShards, parityTiles)
        return allShards.mapIndexed { tileIdx, shard ->
            packTile(transferId, frameIndex, totalFrames, tileIdx, dataTiles, parityTiles, shard)
        }
    }

    @Test
    fun base45RoundTripAndReedSolomonErasureRecovery() {
        val sample = "light-beam optical transfer".toByteArray(Charsets.UTF_8)
        val encoded = LightBeamCore.b45encode(sample)
        assertArrayEquals(sample, LightBeamCore.b45decode(encoded))

        val dataShards = List(6) { idx ->
            ByteArray(32) { pos -> ((idx * 37 + pos * 13) and 0xFF).toByte() }
        }
        val all = LightBeamCore.encodeShards(dataShards, parityCount = 2)
        // Drop data shards 1 and 4, recover strictly using the remaining 4 data + 2 parity shards!
        val surviving = mapOf(
            0 to all[0],
            2 to all[2],
            3 to all[3],
            5 to all[5],
            6 to all[6],
            7 to all[7],
        )
        val recovered = LightBeamCore.decodeShards(surviving, dataCount = 6, parityCount = 2, shardLen = 32)
        assertEquals(6, recovered.size)
        for (i in 0 until 6) {
            assertArrayEquals("Shard $i mismatch", dataShards[i], recovered[i])
        }
    }

    @Test
    fun liveSessionRecoversDroppedFrameViaInterFrameLbr1RepairAndVerifiesSha256() {
        val payload = ("def hello():\n    return 'light-beam android live decode!'\n".repeat(12))
            .toByteArray(Charsets.UTF_8)
        val compressed = deflate(payload)
        val half = compressed.size / 2
        val chunk0 = compressed.copyOfRange(0, half)
        val chunk1 = compressed.copyOfRange(half, compressed.size)

        val transferId = 0x12345678L
        val batchId = 0xAABBCCDDL

        val fb0 = buildLbf2Block(
            transferId, 0, 2, "app.py", "src/app.py", payload, compressed, 0, chunk0, batchId, 0, 2
        )
        val fb1 = buildLbf2Block(
            transferId, 1, 2, "app.py", "src/app.py", payload, compressed, half, chunk1, batchId, 1, 2
        )

        // Build LBR1 inter-frame repair parity for the 2-frame stripe
        val stripePayloadLen = maxOf(fb0.size, fb1.size)
        val pad0 = fb0.copyOf(stripePayloadLen)
        val pad1 = fb1.copyOf(stripePayloadLen)
        val repairPayload = LightBeamCore.encodeShards(listOf(pad0, pad1), parityCount = 1)[2]
        val lbr1 = buildLbr1Block(batchId, 2, stripeId = 0, stripeStart = 0, 2, 1, 0, repairPayload)

        val session = LightBeamCore.LightBeamLiveSession()

        // Feed Frame 0 with 2 missing tiles (intra-frame RS recovers it from 6/8 tiles!)
        val f0Tiles = tileize(fb0, transferId, 0, 2, dataTiles = 6, parityTiles = 2)
        val r0 = session.ingestQrTexts(listOf(f0Tiles[0], f0Tiles[2], f0Tiles[3], f0Tiles[5], f0Tiles[6], f0Tiles[7]))
        assertEquals(6, r0.validTiles)
        assertFalse(r0.summary.isComplete)
        assertEquals(1, r0.summary.capturedSource)
        assertEquals(2, r0.summary.totalSource)

        // COMPLETELY DROP Frame 1! Feed only the LBR1 repair frame (with 1 missing tile)!
        val repTiles = tileize(lbr1, 0x99999999L, 0, 1, dataTiles = 6, parityTiles = 2)
        val rRep = session.ingestQrTexts(repTiles.drop(1))
        assertTrue(rRep.summary.isComplete)
        assertEquals(2, rRep.summary.capturedSource)
        assertEquals(1, rRep.summary.recoveredViaRepair)

        val files = session.assembleFiles()
        assertEquals(1, files.size)
        assertEquals("src/app.py", files[0].path)
        assertArrayEquals(payload, files[0].data)
    }

    @Test
    fun colorDetectionAndCrosstalkUnmixingRecoverPureRgbPlanes() {
        val w = 64
        val h = 64
        val argb = IntArray(w * h)
        // Synthesize vivid RGB pixels with 18% Bayer crosstalk & black lift
        for (y in 0 until h) {
            for (x in 0 until w) {
                val rOn = if (x < 32) 1.0 else 0.0
                val gOn = if (y < 32) 1.0 else 0.0
                val bOn = if ((x + y) % 16 < 8) 1.0 else 0.0
                val r = (12.0 + 210.0 * rOn + 28.0 * gOn + 10.0 * bOn).toInt().coerceIn(0, 255)
                val g = (12.0 + 24.0 * rOn + 210.0 * gOn + 24.0 * bOn).toInt().coerceIn(0, 255)
                val b = (12.0 + 10.0 * rOn + 26.0 * gOn + 210.0 * bOn).toInt().coerceIn(0, 255)
                argb[y * w + x] = (0xFF shl 24) or (r shl 16) or (g shl 8) or b
            }
        }
        assertTrue(QrFrameDecoder.detectColorQrFrame(argb, w, h))
        val (rPlane, gPlane, _) = QrFrameDecoder.unmixRgbChannels(argb, w, h)
        // Top-left (x=4, y=4): R=ON, G=ON
        assertTrue((rPlane[4 * w + 4].toInt() and 0xFF) > 180)
        assertTrue((gPlane[4 * w + 4].toInt() and 0xFF) > 180)
        // Top-right (x=48, y=4): R=OFF, G=ON
        assertTrue((rPlane[4 * w + 48].toInt() and 0xFF) < 70)
        assertTrue((gPlane[4 * w + 48].toInt() and 0xFF) > 180)
    }
}
