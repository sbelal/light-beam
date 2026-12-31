package com.lightbeam.capture

import android.graphics.Bitmap
import java.io.File
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

data class SpooledFrame(
    val id: Int,
    val file: File,
    val width: Int,
    val height: Int,
    val bytes: Long,
    val hasContrast: Boolean,
)

data class SpoolerStats(
    val workerCount: Int,
    val queuedFrames: Int,
    val activeWorkers: Int,
    val pendingBytes: Long,
    val spooledTotal: Int,
)

/**
 * Off-main-thread Disk-Backed Compressed Frame Spooler + Parallel Multi-Worker Drainer.
 *
 * Mirrors `/capture`'s `spool_worker.js` + `wasm_worker.js` architecture natively on Android:
 *   1. Camera producer hands off a downscaled Bitmap -> single spool-writer thread compresses
 *      to JPEG (~150KB) directly onto `cacheDir/spool/f_XXXXXX.jpg` (~0 MB heap growth).
 *   2. Unbounded disk-backed FIFO queue feeds `2..6` parallel QR decoder worker threads.
 *   3. Each worker decodes monochrome (8-tile) or RGB color (24-tile) frames, invokes
 *      [onFrameDecoded], and IMMEDIATELY deletes the consumed JPEG from `spoolDir`.
 *   4. Continues draining buffered disk frames even after capture stops; wipes `spoolDir`
 *      immediately on 100% completion or Reset.
 */
class DiskFrameSpooler(
    private val spoolDir: File,
    val workerCount: Int = min(6, max(2, Runtime.getRuntime().availableProcessors() - 1)),
    private val onFrameDecoded: (SpooledFrame, FrameScanResult, Boolean) -> Unit,
    private val onDrainFinished: () -> Unit,
) {
    private val maxGrabDim = 1920
    private val queue = LinkedBlockingQueue<SpooledFrame>()
    private val writerExecutor: ExecutorService = Executors.newSingleThreadExecutor()
    private val workerExecutor: ExecutorService = Executors.newFixedThreadPool(workerCount)

    private val accepting = AtomicBoolean(false)
    private val draining = AtomicBoolean(false)
    private val shutdown = AtomicBoolean(false)
    private val nextSeq = AtomicInteger(0)
    private val inFlightWrites = AtomicInteger(0)
    private val activeWorkers = AtomicInteger(0)
    private val pendingBytes = AtomicLong(0L)
    private val spooledTotal = AtomicInteger(0)

    init {
        spoolDir.mkdirs()
        clearDiskFiles()
        startWorkers()
    }

    private fun startWorkers() {
        for (i in 0 until workerCount) {
            workerExecutor.execute {
                while (!shutdown.get()) {
                    val item = try {
                        queue.take()
                    } catch (_: InterruptedException) {
                        break
                    }
                    if (shutdown.get()) {
                        item.file.delete()
                        break
                    }
                    activeWorkers.incrementAndGet()
                    try {
                        val scan = QrFrameDecoder.decodeJpegFile(item.file)
                        if (scan != null) {
                            onFrameDecoded(item, scan, false)
                        }
                    } catch (_: Exception) {
                        // Resilient to malformed or cleared spool files
                    } finally {
                        item.file.delete()
                        pendingBytes.addAndGet(-item.bytes).let { if (it < 0) pendingBytes.set(0L) }
                        activeWorkers.decrementAndGet()
                        checkDrainCompletion()
                    }
                }
            }
        }
    }

    fun startSpooling() {
        draining.set(false)
        accepting.set(true)
    }

    fun stopSpoolingAndDrain(): Boolean {
        accepting.set(false)
        val hasPending = queue.isNotEmpty() || activeWorkers.get() > 0 || inFlightWrites.get() > 0
        if (hasPending) {
            draining.set(true)
        }
        return hasPending
    }

    fun isDraining(): Boolean = draining.get()

    /**
     * Enqueues a captured Bitmap onto the dedicated spool-writer thread.
     * Takes ownership of [bitmap] and recycles it after writing to disk.
     * Returns false if backpressure (>3 bitmaps currently compressing) drops this frame.
     */
    fun spoolBitmap(bitmap: Bitmap, hasContrast: Boolean): Boolean {
        if (!accepting.get() || shutdown.get() || inFlightWrites.get() >= 3) {
            bitmap.recycle()
            return false
        }
        inFlightWrites.incrementAndGet()
        writerExecutor.execute {
            try {
                if (!accepting.get() || shutdown.get()) return@execute
                val scaled = scaleToMaxDim(bitmap)
                val seq = nextSeq.incrementAndGet()
                val file = File(spoolDir, "f_${String.format("%06d", seq)}.jpg")
                try {
                    file.outputStream().use { out ->
                        scaled.compress(Bitmap.CompressFormat.JPEG, 90, out)
                    }
                    val size = file.length()
                    pendingBytes.addAndGet(size)
                    spooledTotal.incrementAndGet()
                    queue.offer(
                        SpooledFrame(
                            id = seq,
                            file = file,
                            width = scaled.width,
                            height = scaled.height,
                            bytes = size,
                            hasContrast = hasContrast,
                        )
                    )
                } finally {
                    if (scaled !== bitmap) scaled.recycle()
                }
            } catch (_: Exception) {
                // Ignore transient write errors
            } finally {
                bitmap.recycle()
                inFlightWrites.decrementAndGet()
                checkDrainCompletion()
            }
        }
        return true
    }

    /** Run a single alignment probe without touching the disk spool queue. */
    fun probeBitmap(bitmap: Bitmap, hasContrast: Boolean) {
        if (shutdown.get() || activeWorkers.get() >= workerCount) {
            bitmap.recycle()
            return
        }
        writerExecutor.execute {
            try {
                val scaled = scaleToMaxDim(bitmap)
                try {
                    val scan = QrFrameDecoder.decodeBitmap(scaled)
                    val dummy = SpooledFrame(0, File(spoolDir, "_probe"), scaled.width, scaled.height, 0L, hasContrast)
                    onFrameDecoded(dummy, scan, true)
                } finally {
                    if (scaled !== bitmap) scaled.recycle()
                }
            } catch (_: Exception) {
            } finally {
                bitmap.recycle()
            }
        }
    }

    fun clearAll() {
        accepting.set(false)
        draining.set(false)
        val dropped = mutableListOf<SpooledFrame>()
        queue.drainTo(dropped)
        for (item in dropped) {
            item.file.delete()
        }
        pendingBytes.set(0L)
        spooledTotal.set(0)
        clearDiskFiles()
    }

    fun stats(): SpoolerStats = SpoolerStats(
        workerCount = workerCount,
        queuedFrames = queue.size,
        activeWorkers = activeWorkers.get(),
        pendingBytes = max(0L, pendingBytes.get()),
        spooledTotal = spooledTotal.get(),
    )

    fun shutdown() {
        shutdown.set(true)
        clearAll()
        writerExecutor.shutdownNow()
        workerExecutor.shutdownNow()
    }

    private fun checkDrainCompletion() {
        if (draining.get() && !accepting.get() &&
            queue.isEmpty() && activeWorkers.get() == 0 && inFlightWrites.get() == 0
        ) {
            if (draining.compareAndSet(true, false)) {
                pendingBytes.set(0L)
                onDrainFinished()
            }
        }
    }

    private fun clearDiskFiles() {
        spoolDir.listFiles()?.forEach { it.delete() }
    }

    private fun scaleToMaxDim(bitmap: Bitmap): Bitmap {
        val w = bitmap.width
        val h = bitmap.height
        val maxD = max(w, h)
        if (maxD <= maxGrabDim) return bitmap
        val scale = maxGrabDim.toFloat() / maxD.toFloat()
        val nw = max(1, (w * scale).roundToInt())
        val nh = max(1, (h * scale).roundToInt())
        return Bitmap.createScaledBitmap(bitmap, nw, nh, true)
    }
}
