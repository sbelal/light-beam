package com.lightbeam.capture

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AlignmentCoachTest {

    @Test
    fun reportsRedOnBlankWallAndYellowOnBlurryMonitor() {
        val wall = AlignmentCoach.computeAlignmentFeedback(emptyList(), 1920, 1080, 0, hasContrast = false)
        assertEquals("err", wall.level)
        assertFalse(wall.aligned)
        assertNull(wall.focusPoint)
        assertTrue(wall.text.lowercase().contains("qr not found"))

        val blur = AlignmentCoach.computeAlignmentFeedback(emptyList(), 1920, 1080, 0, hasContrast = true)
        assertEquals("warn", blur.level)
        assertFalse(blur.aligned)
        assertEquals(0.5f, blur.focusPoint!!.x, 0.01f)
        assertTrue(blur.text.lowercase().contains("qr not readable"))
    }

    @Test
    fun coachesEdgeClippingDistanceAndAlignedMonoOrColorFrames() {
        val leftClip = listOf(
            QrBox(10f, 200f, 400f, 590f),
            QrBox(430f, 200f, 820f, 590f),
        )
        val rLeft = AlignmentCoach.computeAlignmentFeedback(leftClip, 1920, 1080, 4, hasContrast = true)
        assertEquals("warn", rLeft.level)
        assertTrue(rLeft.text.lowercase().contains("move camera to the left"))

        val ideal = listOf(
            QrBox(100f, 120f, 480f, 500f),
            QrBox(520f, 120f, 900f, 500f),
            QrBox(940f, 120f, 1320f, 500f),
            QrBox(1360f, 120f, 1740f, 500f),
            QrBox(100f, 540f, 480f, 920f),
            QrBox(520f, 540f, 900f, 920f),
            QrBox(940f, 540f, 1320f, 920f),
            QrBox(1360f, 540f, 1740f, 920f),
        )
        val rMono = AlignmentCoach.computeAlignmentFeedback(ideal, 1920, 1080, 8, hasContrast = true, isColor = false)
        assertEquals("ok", rMono.level)
        assertTrue(rMono.aligned)
        assertTrue(rMono.text.contains("8/8"))

        val rColor = AlignmentCoach.computeAlignmentFeedback(ideal, 1920, 1080, 21, hasContrast = true, isColor = true)
        assertEquals("ok", rColor.level)
        assertTrue(rColor.aligned)
        assertTrue(rColor.text.contains("21/24"))
    }
}
