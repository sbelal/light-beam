package com.lightbeam.capture

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.LuminanceSource
import com.google.zxing.NotFoundException
import com.google.zxing.Result
import com.google.zxing.common.GlobalHistogramBinarizer
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.multi.qrcode.QRCodeMultiReader
import java.io.File
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

data class FrameScanResult(
    val texts: List<String>,
    val boxes: List<QrBox>,
    val width: Int,
    val height: Int,
    val isColor: Boolean,
    val elapsedMs: Long,
)

/**
 * Multi-QR frame decoder supporting both monochrome (8-tile) and 3-channel RGB
 * color-multiplexed (24-tile) light-beam frames via blind 3x3 crosstalk/AWB unmixing.
 *
 * Uses pure-Java `com.google.zxing:core` (`QRCodeMultiReader`) so it runs 100% offline
 * across all Android devices and JVM unit tests with zero external native binaries.
 */
object QrFrameDecoder {

    private class GrayLuminanceSource(
        private val gray: ByteArray,
        private val dataWidth: Int,
        private val dataHeight: Int,
        private val left: Int = 0,
        private val top: Int = 0,
        cropW: Int = dataWidth,
        cropH: Int = dataHeight,
    ) : LuminanceSource(cropW, cropH) {

        override fun getRow(y: Int, row: ByteArray?): ByteArray {
            val w = width
            val out = if (row == null || row.size < w) ByteArray(w) else row
            val offset = (top + y) * dataWidth + left
            System.arraycopy(gray, offset, out, 0, w)
            return out
        }

        override fun getMatrix(): ByteArray {
            val w = width
            val h = height
            if (w == dataWidth && h == dataHeight && left == 0 && top == 0) return gray
            val out = ByteArray(w * h)
            var dst = 0
            for (y in 0 until h) {
                val src = (top + y) * dataWidth + left
                System.arraycopy(gray, src, out, dst, w)
                dst += w
            }
            return out
        }

        override fun isCropSupported(): Boolean = true

        override fun crop(left: Int, top: Int, width: Int, height: Int): LuminanceSource =
            GrayLuminanceSource(
                gray = gray,
                dataWidth = dataWidth,
                dataHeight = dataHeight,
                left = this.left + left,
                top = this.top + top,
                cropW = width,
                cropH = height,
            )
    }

    private val fastHints: Map<DecodeHintType, Any> = mapOf(
        DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE),
        DecodeHintType.CHARACTER_SET to "ISO-8859-1",
    )

    private val harderHints: Map<DecodeHintType, Any> = mapOf(
        DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE),
        DecodeHintType.CHARACTER_SET to "ISO-8859-1",
        DecodeHintType.TRY_HARDER to true,
    )

    fun detectColorQrFrame(argb: IntArray, width: Int, height: Int): Boolean {
        val totalPx = width * height
        if (totalPx <= 0 || argb.size < totalPx) return false
        val step = max(4, totalPx / 6000)
        var sampled = 0
        var vivid = 0
        var p = 0
        while (p < totalPx) {
            val px = argb[p]
            val r = (px ushr 16) and 0xFF
            val g = (px ushr 8) and 0xFF
            val b = px and 0xFF
            val mx = max(r, max(g, b))
            val mn = min(r, min(g, b))
            if (mx - mn >= 60) vivid++
            sampled++
            p += step
        }
        return sampled > 0 && (vivid.toDouble() / sampled.toDouble()) >= 0.08
    }

    private fun invert3x3(m: DoubleArray): DoubleArray? {
        val a = m[0]; val b = m[1]; val c = m[2]
        val d = m[3]; val e = m[4]; val f = m[5]
        val g = m[6]; val h = m[7]; val i = m[8]
        val A = e * i - f * h
        val B = -(d * i - f * g)
        val C = d * h - e * g
        val D = -(b * i - c * h)
        val E = a * i - c * g
        val F = -(a * h - b * g)
        val G = b * f - c * e
        val H = -(a * f - c * d)
        val I = a * e - b * d
        val det = a * A + b * B + c * C
        if (!det.isFinite() || abs(det) < 1e-3) return null
        val invDet = 1.0 / det
        return doubleArrayOf(
            A * invDet, D * invDet, G * invDet,
            B * invDet, E * invDet, H * invDet,
            C * invDet, F * invDet, I * invDet,
        )
    }

    /**
     * Blind 3x3 crosstalk & AWB unmixing mirroring `wasm_worker.js`'s `unmixRgbChannels()`.
     * Returns separated (R, G, B) grayscale luminance planes ready for independent QR decoding.
     */
    fun unmixRgbChannels(argb: IntArray, width: Int, height: Int): Triple<ByteArray, ByteArray, ByteArray> {
        val totalPx = width * height
        val chR = ByteArray(totalPx)
        val chG = ByteArray(totalPx)
        val chB = ByteArray(totalPx)

        val step = max(4, totalPx / 8000)
        var kSumR = 0.0; var kSumG = 0.0; var kSumB = 0.0; var kCnt = 0
        var rSumR = 0.0; var rSumG = 0.0; var rSumB = 0.0; var rCnt = 0
        var gSumR = 0.0; var gSumG = 0.0; var gSumB = 0.0; var gCnt = 0
        var bSumR = 0.0; var bSumG = 0.0; var bSumB = 0.0; var bCnt = 0
        var rMin = 255; var rMax = 0; var gMin = 255; var gMax = 0; var bMin = 255; var bMax = 0

        var p = 0
        while (p < totalPx) {
            val px = argb[p]
            val r = (px ushr 16) and 0xFF
            val g = (px ushr 8) and 0xFF
            val b = px and 0xFF
            if (r < rMin) rMin = r; if (r > rMax) rMax = r
            if (g < gMin) gMin = g; if (g > gMax) gMax = g
            if (b < bMin) bMin = b; if (b > bMax) bMax = b
            val luma = (r * 77 + g * 150 + b * 29) ushr 8
            if (luma < 45) {
                kSumR += r; kSumG += g; kSumB += b; kCnt++
            }
            val rDom = r - max(g, b)
            val gDom = g - max(r, b)
            val bDom = b - max(r, g)
            if (rDom > 70) { rSumR += r; rSumG += g; rSumB += b; rCnt++ }
            if (gDom > 70) { gSumR += r; gSumG += g; gSumB += b; gCnt++ }
            if (bDom > 70) { bSumR += r; bSumG += g; bSumB += b; bCnt++ }
            p += step
        }

        var inv: DoubleArray? = null
        var kR = 0.0; var kG = 0.0; var kB = 0.0
        if (rCnt >= 10 && gCnt >= 10 && bCnt >= 10) {
            kR = if (kCnt >= 10) kSumR / kCnt else rMin.toDouble()
            kG = if (kCnt >= 10) kSumG / kCnt else gMin.toDouble()
            kB = if (kCnt >= 10) kSumB / kCnt else bMin.toDouble()
            val mat = doubleArrayOf(
                (rSumR / rCnt) - kR, (gSumR / gCnt) - kR, (bSumR / bCnt) - kR,
                (rSumG / rCnt) - kG, (gSumG / gCnt) - kG, (bSumG / bCnt) - kG,
                (rSumB / rCnt) - kB, (gSumB / gCnt) - kB, (bSumB / bCnt) - kB,
            )
            inv = invert3x3(mat)
        }

        if (inv != null) {
            val m0 = inv[0] * 255.0; val m1 = inv[1] * 255.0; val m2 = inv[2] * 255.0
            val m3 = inv[3] * 255.0; val m4 = inv[4] * 255.0; val m5 = inv[5] * 255.0
            val m6 = inv[6] * 255.0; val m7 = inv[7] * 255.0; val m8 = inv[8] * 255.0
            for (i in 0 until totalPx) {
                val px = argb[i]
                val dr = ((px ushr 16) and 0xFF) - kR
                val dg = ((px ushr 8) and 0xFF) - kG
                val db = (px and 0xFF) - kB
                chR[i] = clampByte(m0 * dr + m1 * dg + m2 * db)
                chG[i] = clampByte(m3 * dr + m4 * dg + m5 * db)
                chB[i] = clampByte(m6 * dr + m7 * dg + m8 * db)
            }
        } else {
            val rScale = 255.0 / max(16, rMax - rMin)
            val gScale = 255.0 / max(16, gMax - gMin)
            val bScale = 255.0 / max(16, bMax - bMin)
            for (i in 0 until totalPx) {
                val px = argb[i]
                chR[i] = clampByte((((px ushr 16) and 0xFF) - rMin) * rScale)
                chG[i] = clampByte((((px ushr 8) and 0xFF) - gMin) * gScale)
                chB[i] = clampByte(((px and 0xFF) - bMin) * bScale)
            }
        }
        return Triple(chR, chG, chB)
    }

    private fun clampByte(v: Double): Byte = when {
        v <= 0.0 -> 0
        v >= 255.0 -> 255.toByte()
        else -> v.toInt().toByte()
    }

    private fun extractBox(result: Result): QrBox? {
        val pts = result.resultPoints ?: return null
        if (pts.isEmpty()) return null
        var minX = Float.POSITIVE_INFINITY
        var minY = Float.POSITIVE_INFINITY
        var maxX = Float.NEGATIVE_INFINITY
        var maxY = Float.NEGATIVE_INFINITY
        for (pt in pts) {
            if (pt == null) continue
            if (pt.x < minX) minX = pt.x
            if (pt.y < minY) minY = pt.y
            if (pt.x > maxX) maxX = pt.x
            if (pt.y > maxY) maxY = pt.y
        }
        if (!minX.isFinite()) return null
        return QrBox(minX, minY, maxX, maxY)
    }

    private fun scanGrayPlane(
        gray: ByteArray,
        width: Int,
        height: Int,
        outTexts: MutableList<String>,
        outBoxes: MutableList<QrBox>,
        seenTexts: MutableSet<String>,
    ) {
        val reader = QRCodeMultiReader()
        val src = GrayLuminanceSource(gray, width, height)
        var found: Array<Result>? = try {
            reader.decodeMultiple(BinaryBitmap(HybridBinarizer(src)), fastHints)
        } catch (_: NotFoundException) {
            null
        } catch (_: Exception) {
            null
        }

        if (found == null || found.size < 6) {
            val extra = try {
                reader.decodeMultiple(BinaryBitmap(GlobalHistogramBinarizer(src)), harderHints)
            } catch (_: Exception) {
                null
            }
            if (extra != null && extra.size > (found?.size ?: 0)) {
                found = extra
            }
        }

        if (found != null) {
            for (r in found) {
                val txt = r.text ?: continue
                if (seenTexts.add(txt)) {
                    outTexts.add(txt)
                    extractBox(r)?.let { outBoxes.add(it) }
                }
            }
        }
    }

    fun decodeArgbFrame(argb: IntArray, width: Int, height: Int): FrameScanResult {
        val t0 = System.nanoTime()
        val texts = mutableListOf<String>()
        val boxes = mutableListOf<QrBox>()
        val seen = HashSet<String>()
        val isColor = detectColorQrFrame(argb, width, height)

        if (isColor) {
            val (rPlane, gPlane, bPlane) = unmixRgbChannels(argb, width, height)
            scanGrayPlane(rPlane, width, height, texts, boxes, seen)
            scanGrayPlane(gPlane, width, height, texts, boxes, seen)
            scanGrayPlane(bPlane, width, height, texts, boxes, seen)
        } else {
            val totalPx = width * height
            val gray = ByteArray(totalPx)
            for (i in 0 until totalPx) {
                val px = argb[i]
                val r = (px ushr 16) and 0xFF
                val g = (px ushr 8) and 0xFF
                val b = px and 0xFF
                gray[i] = ((r * 77 + g * 150 + b * 29) ushr 8).toByte()
            }
            scanGrayPlane(gray, width, height, texts, boxes, seen)
        }

        val elapsedMs = (System.nanoTime() - t0) / 1_000_000L
        return FrameScanResult(
            texts = texts,
            boxes = boxes,
            width = width,
            height = height,
            isColor = isColor,
            elapsedMs = elapsedMs,
        )
    }

    fun decodeBitmap(bitmap: Bitmap): FrameScanResult {
        val w = bitmap.width
        val h = bitmap.height
        val argb = IntArray(w * h)
        bitmap.getPixels(argb, 0, w, 0, 0, w, h)
        return decodeArgbFrame(argb, w, h)
    }

    fun decodeJpegFile(file: File): FrameScanResult? {
        if (!file.isFile) return null
        val opts = BitmapFactory.Options().apply {
            inPreferredConfig = Bitmap.Config.ARGB_8888
        }
        val bmp = BitmapFactory.decodeFile(file.absolutePath, opts) ?: return null
        return try {
            decodeBitmap(bmp)
        } finally {
            bmp.recycle()
        }
    }
}
