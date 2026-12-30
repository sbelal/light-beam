package com.lightbeam.capture

import java.nio.ByteBuffer
import kotlin.math.abs

/**
 * Per-frame diagnostics emitted by [StabilityDetector].
 */
data class StabilityObservation(
    val shouldCapture: Boolean,
    val motionMad: Double,
    val diffFromLastCapture: Double,
    val stableRun: Int,
)

/**
 * Detects monitor frame transitions from downscaled luma grids and triggers
 * snapshots once a new frame has finished rendering and settled.
 *
 * Works directly off CameraX's YUV_420_888 luma (Y) plane with zero bitmap
 * allocation overhead.
 */
class StabilityDetector(
    val changeThreshold: Double = 10.0,
    val stableThreshold: Double = 2.8,
    val stableFrames: Int = 3,
    val gridWidth: Int = 160,
    val gridHeight: Int = 90,
) {
    private var prevLuma: ByteArray? = null
    private var lastCapturedLuma: ByteArray? = null
    private var stableRun: Int = 0

    @Synchronized
    fun reset() {
        prevLuma = null
        lastCapturedLuma = null
        stableRun = 0
    }

    /**
     * Downsample a CameraX Y-plane [ByteBuffer] into a compact [gridWidth] x [gridHeight]
     * unsigned byte array.
     */
    fun sampleLumaPlane(
        yBuffer: ByteBuffer,
        width: Int,
        height: Int,
        rowStride: Int,
        pixelStride: Int,
    ): ByteArray {
        val out = ByteArray(gridWidth * gridHeight)
        val duplicate = yBuffer.duplicate()
        val limit = duplicate.limit()
        var outIdx = 0
        for (gy in 0 until gridHeight) {
            val sy = (gy * height) / gridHeight
            val rowBase = sy * rowStride
            for (gx in 0 until gridWidth) {
                val sx = (gx * width) / gridWidth
                val offset = rowBase + sx * pixelStride
                out[outIdx++] = if (offset in 0 until limit) duplicate.get(offset) else 0
            }
        }
        return out
    }

    /**
     * Feed one downscaled luma frame (length = gridWidth * gridHeight) and decide
     * whether to fire an automatic snapshot.
     */
    @Synchronized
    fun observe(luma: ByteArray): StabilityObservation {
        require(luma.size == gridWidth * gridHeight) {
            "Expected luma size ${gridWidth * gridHeight}, got ${luma.size}"
        }

        val prev = prevLuma
        val motion = if (prev == null) {
            stableRun = 1
            0.0
        } else {
            val m = meanAbsDiff(luma, prev)
            if (m <= stableThreshold) {
                stableRun += 1
            } else {
                stableRun = 1
            }
            m
        }
        prevLuma = luma.copyOf()

        val lastCap = lastCapturedLuma
        val diffCap = if (lastCap == null) 255.0 else meanAbsDiff(luma, lastCap)
        val isNewContent = lastCap == null || diffCap >= changeThreshold
        val shouldCap = isNewContent && stableRun >= stableFrames
        if (shouldCap) {
            lastCapturedLuma = luma.copyOf()
        }

        return StabilityObservation(
            shouldCapture = shouldCap,
            motionMad = motion,
            diffFromLastCapture = diffCap,
            stableRun = stableRun,
        )
    }

    companion object {
        fun meanAbsDiff(a: ByteArray, b: ByteArray): Double {
            if (a.isEmpty() || a.size != b.size) return 0.0
            var sum = 0L
            for (i in a.indices) {
                val va = a[i].toInt() and 0xFF
                val vb = b[i].toInt() and 0xFF
                sum += abs(va - vb)
            }
            return sum.toDouble() / a.size.toDouble()
        }

        /**
         * Fast visual check distinguishing high-contrast QR monitor frames from
         * low-contrast walls, desks, or severely defocused scenes.
         */
        fun hasQrVisualSignature(
            luma: ByteArray,
            gridWidth: Int = 160,
            gridHeight: Int = 90,
        ): Boolean {
            if (luma.size < gridWidth * gridHeight) return false
            val hist = IntArray(256)
            var strongEdges = 0
            for (y in 0 until gridHeight) {
                val row = y * gridWidth
                for (x in 0 until gridWidth) {
                    val v = luma[row + x].toInt() and 0xFF
                    hist[v]++
                    if (x > 0 && abs(v - (luma[row + x - 1].toInt() and 0xFF)) >= 40) {
                        strongEdges++
                    }
                    if (y > 0 && abs(v - (luma[row - gridWidth + x].toInt() and 0xFF)) >= 40) {
                        strongEdges++
                    }
                }
            }
            val total = gridWidth * gridHeight
            val threshold5 = (total * 0.05).toInt()
            var acc = 0
            var p05 = 0
            for (i in 0 until 256) {
                acc += hist[i]
                if (acc >= threshold5) {
                    p05 = i
                    break
                }
            }
            acc = 0
            var p95 = 255
            for (i in 255 downTo 0) {
                acc += hist[i]
                if (acc >= threshold5) {
                    p95 = i
                    break
                }
            }
            val contrast = p95 - p05
            val edgeRatio = strongEdges.toDouble() / (2.0 * total.toDouble())
            return contrast >= 65 && edgeRatio >= 0.03
        }
    }
}
