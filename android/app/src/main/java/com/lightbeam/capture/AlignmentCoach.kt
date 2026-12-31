package com.lightbeam.capture

import kotlin.math.max
import kotlin.math.min

data class QrBox(
    val minX: Float,
    val minY: Float,
    val maxX: Float,
    val maxY: Float,
) {
    val w: Float get() = max(0f, maxX - minX)
    val h: Float get() = max(0f, maxY - minY)
}

data class FocusPoint(
    val x: Float,
    val y: Float,
)

data class AlignmentFeedback(
    val level: String, // "ok" | "warn" | "err"
    val aligned: Boolean,
    val focusPoint: FocusPoint?,
    val text: String,
)

/**
 * Real-time QR geometry alignment coach mirroring `/capture`'s `computeAlignmentFeedback()`.
 * Supports both monochrome (8-tile) and 3-channel RGB color (24-tile) light-beam frames.
 */
object AlignmentCoach {
    fun computeAlignmentFeedback(
        boxes: List<QrBox>,
        frameW: Int,
        frameH: Int,
        validTileCount: Int,
        hasContrast: Boolean,
        isColor: Boolean = false,
    ): AlignmentFeedback {
        val maxTiles = if (isColor) 24 else 8
        val minLocked = if (isColor) 16 else 6

        if (validTileCount <= 0) {
            return if (hasContrast) {
                AlignmentFeedback(
                    level = "warn",
                    aligned = false,
                    focusPoint = FocusPoint(0.5f, 0.5f),
                    text = "QR not readable — Hold steady, move closer, or tap to focus",
                )
            } else {
                AlignmentFeedback(
                    level = "err",
                    aligned = false,
                    focusPoint = null,
                    text = "QR not found — Aim camera at the monitor",
                )
            }
        }

        val w = max(1, frameW).toFloat()
        val h = max(1, frameH).toFloat()
        if (boxes.isEmpty()) {
            return if (validTileCount >= minLocked) {
                AlignmentFeedback(
                    level = "ok",
                    aligned = true,
                    focusPoint = FocusPoint(0.5f, 0.5f),
                    text = "Aligned · $validTileCount/$maxTiles tiles locked",
                )
            } else {
                AlignmentFeedback(
                    level = "warn",
                    aligned = false,
                    focusPoint = FocusPoint(0.5f, 0.5f),
                    text = "Hold steady — Only $validTileCount/$maxTiles tiles readable",
                )
            }
        }

        var minX = Float.POSITIVE_INFINITY
        var minY = Float.POSITIVE_INFINITY
        var maxX = Float.NEGATIVE_INFINITY
        var maxY = Float.NEGATIVE_INFINITY
        var sumTileW = 0f
        for (b in boxes) {
            if (b.minX < minX) minX = b.minX
            if (b.minY < minY) minY = b.minY
            if (b.maxX > maxX) maxX = b.maxX
            if (b.maxY > maxY) maxY = b.maxY
            sumTileW += b.w
        }

        val avgTileRatio = (sumTileW / boxes.size) / w
        val spanX = (maxX - minX) / w
        val spanY = (maxY - minY) / h
        val focusPoint = FocusPoint(
            x = min(0.95f, max(0.05f, ((minX + maxX) * 0.5f) / w)),
            y = min(0.95f, max(0.05f, ((minY + maxY) * 0.5f) / h)),
        )

        val touchLeft = minX < w * 0.025f
        val touchRight = maxX > w * 0.975f
        val touchTop = minY < h * 0.025f
        val touchBottom = maxY > h * 0.975f

        if (validTileCount < minLocked) {
            return when {
                touchLeft && !touchRight -> AlignmentFeedback(
                    "warn", false, focusPoint, "Move camera to the left ($validTileCount/$maxTiles)"
                )
                touchRight && !touchLeft -> AlignmentFeedback(
                    "warn", false, focusPoint, "Move camera to the right ($validTileCount/$maxTiles)"
                )
                touchTop && !touchBottom -> AlignmentFeedback(
                    "warn", false, focusPoint, "Tilt camera up ($validTileCount/$maxTiles)"
                )
                touchBottom && !touchTop -> AlignmentFeedback(
                    "warn", false, focusPoint, "Tilt camera down ($validTileCount/$maxTiles)"
                )
                avgTileRatio < 0.115f -> AlignmentFeedback(
                    "warn", false, focusPoint, "Place camera closer ($validTileCount/$maxTiles)"
                )
                else -> AlignmentFeedback(
                    "warn", false, focusPoint, "Hold steady / reduce glare ($validTileCount/$maxTiles)"
                )
            }
        }

        if (avgTileRatio < 0.125f) {
            return AlignmentFeedback(
                "warn", true, focusPoint, "Place camera slightly closer ($validTileCount/$maxTiles)"
            )
        }
        if ((touchLeft && touchRight) || (touchTop && touchBottom) || spanX > 0.95f || spanY > 0.95f) {
            return AlignmentFeedback(
                "warn", true, focusPoint, "Move slightly back from screen ($validTileCount/$maxTiles)"
            )
        }
        return AlignmentFeedback(
            level = "ok",
            aligned = true,
            focusPoint = focusPoint,
            text = "Aligned · $validTileCount/$maxTiles tiles locked",
        )
    }
}
