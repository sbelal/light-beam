package com.lightbeam.capture

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.ByteBuffer

class StabilityDetectorTest {

    private fun makeLuma(bg: Int, blockStartX: Int, blockEndX: Int, fg: Int): ByteArray {
        val w = 160
        val h = 90
        val arr = ByteArray(w * h) { bg.toByte() }
        for (y in 10 until 80) {
            for (x in blockStartX until blockEndX) {
                arr[y * w + x] = fg.toByte()
            }
        }
        return arr
    }

    @Test
    fun detectsSlideTransitionAndSuppressesDuplicates() {
        val det = StabilityDetector(changeThreshold = 10.0, stableThreshold = 2.5, stableFrames = 3)
        val slideA = makeLuma(bg = 240, blockStartX = 15, blockEndX = 65, fg = 15)
        val slideB = makeLuma(bg = 240, blockStartX = 95, blockEndX = 145, fg = 10)
        val transition = ByteArray(slideA.size) { i ->
            (((slideA[i].toInt() and 0xFF) + (slideB[i].toInt() and 0xFF)) / 2).toByte()
        }

        // Slide A settles on 3rd consecutive frame -> captures once, then stays silent
        assertFalse(det.observe(slideA).shouldCapture)
        assertFalse(det.observe(slideA).shouldCapture)
        assertTrue(det.observe(slideA).shouldCapture)
        assertFalse(det.observe(slideA).shouldCapture)
        assertFalse(det.observe(slideA).shouldCapture)

        // Mid-transition blur must not trigger capture
        assertFalse(det.observe(transition).shouldCapture)

        // Slide B settles on 3rd consecutive frame -> captures once
        assertFalse(det.observe(slideB).shouldCapture)
        assertFalse(det.observe(slideB).shouldCapture)
        assertTrue(det.observe(slideB).shouldCapture)
        assertFalse(det.observe(slideB).shouldCapture)
    }

    @Test
    fun sampleLumaPlaneHandlesStridedBuffer() {
        val det = StabilityDetector(gridWidth = 4, gridHeight = 2)
        val width = 8
        val height = 4
        val rowStride = 10
        val buf = ByteBuffer.allocate(height * rowStride)
        for (y in 0 until height) {
            for (x in 0 until width) {
                buf.put(y * rowStride + x, (y * 50 + x * 5).toByte())
            }
        }
        val sampled = det.sampleLumaPlane(buf, width, height, rowStride, pixelStride = 1)
        assertEquals(8, sampled.size)
        assertEquals(0, sampled[0].toInt() and 0xFF)
        assertEquals(100, sampled[4].toInt() and 0xFF)
    }
}
