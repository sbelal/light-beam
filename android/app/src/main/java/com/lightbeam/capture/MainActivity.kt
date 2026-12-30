package com.lightbeam.capture

import android.Manifest
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.Color
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.util.Size
import android.view.GestureDetector
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.camera.core.Camera
import androidx.camera.core.CameraSelector
import androidx.camera.core.FocusMeteringAction
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageCapture
import androidx.camera.core.ImageCaptureException
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.core.resolutionselector.ResolutionSelector
import androidx.camera.core.resolutionselector.ResolutionStrategy
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.lifecycle.lifecycleScope
import com.lightbeam.capture.databinding.ActivityMainBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlin.math.abs

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var cameraExecutor: ExecutorService
    private lateinit var jpegExecutor: ExecutorService

    private var cameraProvider: ProcessCameraProvider? = null
    private var imageCapture: ImageCapture? = null
    private var camera: Camera? = null

    // High-throughput stability detector (1-frame settle + QR visual contrast gate)
    private val stabilityDetector = StabilityDetector(
        changeThreshold = 4.5,
        stableThreshold = 4.5,
        stableFrames = 1,
    )
    private val syncClient = SenderSyncClient()

    private val snapshots = mutableListOf<File>()
    private val airGapWatching = AtomicBoolean(false)
    private val inFlightSaves = AtomicInteger(0)
    private var syncedJob: Job? = null
    private var cameraActive = false
    private var startAutoAfterCameraReady = false
    private var drawerOpen = false
    private var inCompletionMode = false

    private lateinit var snapshotsDir: File
    private lateinit var exportsDir: File
    private lateinit var swipeDetector: GestureDetector

    private val cameraPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            if (granted) {
                startCameraAndMaybeCapture()
            } else {
                binding.heroSubText.text = "Camera permission is required to capture frames."
                Toast.makeText(this, "Camera permission denied", Toast.LENGTH_LONG).show()
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        cameraExecutor = Executors.newSingleThreadExecutor()
        // Dedicated 4-thread pool so JPEG encoding never stalls CameraX frame ingestion
        jpegExecutor = Executors.newFixedThreadPool(4)
        snapshotsDir = File(cacheDir, "snapshots").apply { mkdirs() }
        exportsDir = File(cacheDir, "exports").apply { mkdirs() }

        loadSavedSettings()
        setupGesturesAndControls()
        enterViewfinderMode(showStartCover = true)
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        // Adjust top HUD spacing smoothly between vertical and horizontal orientations
        val isLandscape = newConfig.orientation == Configuration.ORIENTATION_LANDSCAPE
        val params = binding.topProgressHud.layoutParams as? android.widget.FrameLayout.LayoutParams
        if (params != null) {
            params.topMargin = if (isLandscape) 8 else 18
            binding.topProgressHud.layoutParams = params
        }
        binding.topPctText.textSize = if (isLandscape) 22f else 28f
    }

    override fun onDestroy() {
        super.onDestroy()
        stopAllAutoCapture()
        stopCameraHardware()
        cameraExecutor.shutdown()
        jpegExecutor.shutdown()
    }

    private fun loadSavedSettings() {
        val prefs = getSharedPreferences("light_beam_prefs", MODE_PRIVATE)
        binding.serverUrlInput.setText(prefs.getString("server_url", ""))
        binding.settleMsInput.setText(prefs.getString("settle_ms", "350"))
    }

    private fun saveSettings() {
        getSharedPreferences("light_beam_prefs", MODE_PRIVATE).edit()
            .putString("server_url", binding.serverUrlInput.text.toString().trim())
            .putString("settle_ms", binding.settleMsInput.text.toString().trim())
            .apply()
    }

    private fun setDrawerOpen(open: Boolean) {
        if (inCompletionMode) return
        drawerOpen = open
        binding.advancedDrawer.visibility = if (open) View.VISIBLE else View.GONE
        binding.drawerBackdrop.visibility = if (open) View.VISIBLE else View.GONE
    }

    private fun enterViewfinderMode(showStartCover: Boolean) {
        inCompletionMode = false
        binding.completionView.visibility = View.GONE
        binding.viewfinderStage.visibility = View.VISIBLE
        if (showStartCover) {
            binding.startOverlay.visibility = View.VISIBLE
            binding.topProgressHud.visibility = View.GONE
            binding.alignmentBorder.visibility = View.INVISIBLE
            binding.centerCoachText.visibility = View.GONE
        } else {
            binding.startOverlay.visibility = View.GONE
            binding.topProgressHud.visibility = View.VISIBLE
        }
        updateActionButtons()
    }

    private fun enterCompletionView(title: String, subtitle: String) {
        setDrawerOpen(false)
        stopAllAutoCapture()
        stopCameraHardware()
        inCompletionMode = true
        binding.viewfinderStage.visibility = View.GONE
        binding.completionView.visibility = View.VISIBLE
        binding.completionTitle.text = title
        binding.completionSubtitle.text = subtitle
        updateActionButtons()
    }

    private fun setAlignmentVisual(level: String, message: String) {
        if (!cameraActive || inCompletionMode) return
        binding.alignmentBorder.visibility = View.VISIBLE
        when (level) {
            "ok" -> {
                binding.alignmentBorder.setBackgroundResource(R.drawable.viewfinder_border)
                binding.centerCoachText.visibility = View.GONE
            }
            "warn" -> {
                binding.alignmentBorder.setBackgroundResource(R.drawable.viewfinder_border_yellow)
                binding.centerCoachText.setBackgroundColor(Color.parseColor("#8078350F"))
                binding.centerCoachText.setTextColor(Color.parseColor("#F0FEF3C7"))
                binding.centerCoachText.text = message
                binding.centerCoachText.visibility = View.VISIBLE
            }
            else -> {
                binding.alignmentBorder.setBackgroundResource(R.drawable.viewfinder_border_red)
                binding.centerCoachText.setBackgroundColor(Color.parseColor("#807F1D1D"))
                binding.centerCoachText.setTextColor(Color.parseColor("#F0FEE2E2"))
                binding.centerCoachText.text = message
                binding.centerCoachText.visibility = View.VISIBLE
            }
        }
    }

    private fun setupGesturesAndControls() {
        swipeDetector = GestureDetector(
            this,
            object : GestureDetector.SimpleOnGestureListener() {
                override fun onFling(
                    e1: MotionEvent?,
                    e2: MotionEvent,
                    velocityX: Float,
                    velocityY: Float,
                ): Boolean {
                    if (e1 == null) return false
                    val dy = e2.y - e1.y
                    val dx = e2.x - e1.x
                    if (dy < -100f && abs(dy) > abs(dx) * 1.2f) {
                        setDrawerOpen(true)
                        return true
                    }
                    if (dy > 100f && drawerOpen) {
                        setDrawerOpen(false)
                        return true
                    }
                    return false
                }

                override fun onSingleTapConfirmed(e: MotionEvent): Boolean {
                    if (drawerOpen || !cameraActive) return false
                    val cam = camera ?: return false
                    val point = binding.previewView.meteringPointFactory.createPoint(e.x, e.y)
                    val action = FocusMeteringAction.Builder(point)
                        .disableAutoCancel()
                        .build()
                    cam.cameraControl.startFocusAndMetering(action)
                    binding.statusDetailText.text = "Focused on tapped region."
                    return true
                }
            },
        )

        binding.previewView.setOnTouchListener { view, event ->
            swipeDetector.onTouchEvent(event)
            if (event.action == MotionEvent.ACTION_UP) {
                view.performClick()
            }
            true
        }

        // Centered "Start Capture" hero button on initial black screen
        binding.heroStartBtn.setOnClickListener {
            beginCaptureFlow()
        }

        binding.gearBtn.setOnClickListener { setDrawerOpen(!drawerOpen) }
        binding.swipeCueText.setOnClickListener { setDrawerOpen(true) }
        binding.closeDrawerBtn.setOnClickListener { setDrawerOpen(false) }
        binding.drawerBackdrop.setOnClickListener { setDrawerOpen(false) }

        binding.quickStopBtn.setOnClickListener {
            stopAllAutoCapture()
        }

        binding.manualSnapBtn.setOnClickListener {
            lifecycleScope.launch {
                try {
                    val idx = snapshots.size + 1
                    val f = captureStillJpeg("manual_${String.format(Locale.US, "%04d", idx)}.jpg")
                    onSnapshotSaved(f, "Manual snap #$idx")
                } catch (e: Exception) {
                    binding.statusDetailText.text = "Snap failed: ${e.message}"
                }
            }
        }

        binding.autoToggleBtn.setOnClickListener {
            saveSettings()
            if (isAutoRunning()) {
                stopAllAutoCapture()
            } else {
                beginCaptureFlow()
            }
        }

        binding.doneViewBtn.setOnClickListener {
            enterCompletionView(
                "Capture Ready (${snapshots.size} frame(s))",
                "Camera viewfinder closed. Share the ZIP archive or latest frame to Email or Google Drive.",
            )
        }

        binding.shareZipBtn.setOnClickListener { exportAndShareZip() }
        binding.completionShareZipBtn.setOnClickListener { exportAndShareZip() }

        binding.shareLatestBtn.setOnClickListener { shareLatestFrame() }
        binding.completionShareLatestBtn.setOnClickListener { shareLatestFrame() }

        binding.uploadUnpackBtn.setOnClickListener {
            saveSettings()
            uploadSnapshotsToUnpacker()
        }
        binding.completionUploadBtn.setOnClickListener {
            saveSettings()
            uploadSnapshotsToUnpacker()
        }

        binding.clearBtn.setOnClickListener {
            resetSession()
        }

        binding.newCaptureBtn.setOnClickListener {
            resetSession()
            enterViewfinderMode(showStartCover = true)
        }

        binding.backToCameraBtn.setOnClickListener {
            enterViewfinderMode(showStartCover = false)
            beginCaptureFlow()
        }

        updateActionButtons()
    }

    private fun resetSession() {
        stopAllAutoCapture()
        snapshots.forEach { it.delete() }
        snapshots.clear()
        stabilityDetector.reset()
        binding.topPctText.text = "0%"
        binding.topFramesText.text = "0 frames"
        binding.meterBar.progress = 0
        binding.statusDetailText.text = "Session reset."
        updateActionButtons()
    }

    private fun beginCaptureFlow() {
        setDrawerOpen(false)
        startAutoAfterCameraReady = true
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) ==
            PackageManager.PERMISSION_GRANTED
        ) {
            if (!cameraActive) {
                startCameraAndMaybeCapture()
            } else {
                launchSelectedCaptureMode()
            }
        } else {
            cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }
    }

    private fun launchSelectedCaptureMode() {
        if (isAutoRunning()) return
        if (binding.radioSynced.isChecked) {
            startSyncedBeamCapture()
        } else {
            startAirGapWatch()
        }
    }

    private fun isAutoRunning(): Boolean =
        airGapWatching.get() || (syncedJob?.isActive == true)

    private fun startCameraAndMaybeCapture() {
        val providerFuture = ProcessCameraProvider.getInstance(this)
        providerFuture.addListener({
            val provider = providerFuture.get()
            cameraProvider = provider

            val preview = Preview.Builder().build().also {
                it.setSurfaceProvider(binding.previewView.surfaceProvider)
            }

            imageCapture = ImageCapture.Builder()
                .setCaptureMode(ImageCapture.CAPTURE_MODE_MINIMIZE_LATENCY)
                .setJpegQuality(90)
                .build()

            val analysisResSelector = ResolutionSelector.Builder()
                .setResolutionStrategy(
                    ResolutionStrategy(
                        Size(1920, 1080),
                        ResolutionStrategy.FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER,
                    )
                )
                .build()

            val analyzer = ImageAnalysis.Builder()
                .setResolutionSelector(analysisResSelector)
                .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                .build()
                .also { analysis ->
                    analysis.setAnalyzer(cameraExecutor) { imageProxy ->
                        processAnalysisFrame(imageProxy)
                    }
                }

            try {
                provider.unbindAll()
                camera = provider.bindToLifecycle(
                    this,
                    CameraSelector.DEFAULT_BACK_CAMERA,
                    preview,
                    imageCapture,
                    analyzer,
                )
                cameraActive = true
                enterViewfinderMode(showStartCover = false)
                setAlignmentVisual("err", "QR not found — Aim camera at the monitor")
                // Lock gentle center focus point onto the stationary face anchor
                camera?.let { cam ->
                    val centerPt = binding.previewView.meteringPointFactory.createPoint(
                        binding.previewView.width / 2f,
                        binding.previewView.height / 2f,
                    )
                    val action = FocusMeteringAction.Builder(centerPt)
                        .setAutoCancelDuration(3, TimeUnit.SECONDS)
                        .build()
                    cam.cameraControl.startFocusAndMetering(action)
                }
                if (startAutoAfterCameraReady) {
                    startAutoAfterCameraReady = false
                    launchSelectedCaptureMode()
                }
            } catch (exc: Exception) {
                binding.heroSubText.text = "Camera failed: ${exc.message}"
                binding.statusDetailText.text = "Camera initialization failed: ${exc.message}"
            }
        }, ContextCompat.getMainExecutor(this))
    }

    private fun stopCameraHardware() {
        cameraProvider?.unbindAll()
        camera = null
        imageCapture = null
        cameraActive = false
    }

    private fun processAnalysisFrame(imageProxy: ImageProxy) {
        try {
            val yPlane = imageProxy.planes[0]
            val luma = stabilityDetector.sampleLumaPlane(
                yBuffer = yPlane.buffer,
                width = imageProxy.width,
                height = imageProxy.height,
                rowStride = yPlane.rowStride,
                pixelStride = yPlane.pixelStride,
            )
            val hasQrContrast = StabilityDetector.hasQrVisualSignature(luma)
            val obs = stabilityDetector.observe(luma)

            runOnUiThread {
                if (!hasQrContrast) {
                    setAlignmentVisual("err", "QR not found — Aim camera at the monitor")
                } else if (obs.motionMad > 7.5) {
                    setAlignmentVisual("warn", "Hold steady — Align monitor in frame")
                } else {
                    setAlignmentVisual("ok", "")
                }
                if (airGapWatching.get()) {
                    binding.statusDetailText.text = String.format(
                        Locale.US,
                        "STREAMING · frames=%d | motion=%.1f | diff=%.1f | queue=%d",
                        snapshots.size,
                        obs.motionMad,
                        obs.diffFromLastCapture,
                        inFlightSaves.get(),
                    )
                }
            }

            // Capture asynchronously on the 4-thread JPEG pool so CameraX never stalls!
            if (airGapWatching.get() && hasQrContrast && obs.shouldCapture && inFlightSaves.get() < 6) {
                val bitmap = imageProxy.toBitmap()
                inFlightSaves.incrementAndGet()
                jpegExecutor.execute {
                    try {
                        val idx = synchronized(snapshots) { snapshots.size + 1 }
                        val file = File(snapshotsDir, "stream_${String.format(Locale.US, "%04d", idx)}.jpg")
                        file.outputStream().use { out ->
                            bitmap.compress(Bitmap.CompressFormat.JPEG, 88, out)
                        }
                        runOnUiThread {
                            onSnapshotSaved(file, "Captured frame #$idx")
                        }
                    } catch (e: Exception) {
                        runOnUiThread {
                            binding.statusDetailText.text = "Frame save error: ${e.message}"
                        }
                    } finally {
                        bitmap.recycle()
                        inFlightSaves.decrementAndGet()
                    }
                }
            }
        } finally {
            imageProxy.close()
        }
    }

    private fun startAirGapWatch() {
        stabilityDetector.reset()
        airGapWatching.set(true)
        binding.autoToggleBtn.text = getString(R.string.btn_stop)
        binding.autoToggleBtn.setBackgroundColor(getColor(R.color.accent_red))
        binding.quickStopBtn.visibility = View.VISIBLE
        binding.topPctText.text = "LIVE"
        binding.statusDetailText.text = "High-speed air-gap capture active..."
        updateActionButtons()
    }

    private fun startSyncedBeamCapture() {
        val rawUrl = binding.serverUrlInput.text.toString().trim()
        if (rawUrl.isEmpty()) {
            Toast.makeText(this, "Enter the Sender Server URL in Advanced Controls first", Toast.LENGTH_SHORT).show()
            setDrawerOpen(true)
            return
        }
        val settleMs = (binding.settleMsInput.text.toString().toLongOrNull() ?: 350L)
            .coerceIn(100L, 5000L)

        binding.autoToggleBtn.text = getString(R.string.btn_stop)
        binding.autoToggleBtn.setBackgroundColor(getColor(R.color.accent_red))
        binding.quickStopBtn.visibility = View.VISIBLE

        syncedJob = lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Connecting to $rawUrl..."
                val manifest = withContext(Dispatchers.IO) { syncClient.fetchManifest(rawUrl) }
                withContext(Dispatchers.IO) { syncClient.pauseSender(rawUrl) }

                val total = maxOf(1, manifest.totalFrames)
                binding.topPctText.text = "0%"
                binding.topFramesText.text = "0 / $total"

                for (i in 0 until total) {
                    val info = manifest.frames.getOrNull(i)
                    val label = info?.encodedPath ?: "frame ${i + 1}/$total"
                    val pct = (((i + 1) * 100) / total).coerceIn(0, 100)
                    binding.topPctText.text = "$pct%"
                    binding.topFramesText.text = "${i + 1} / $total"
                    binding.meterBar.progress = pct
                    binding.statusDetailText.text = "Stepping ${i + 1}/$total: $label"

                    withContext(Dispatchers.IO) { syncClient.jumpToFrame(rawUrl, i) }
                    delay(settleMs)

                    val pad = String.format(Locale.US, "%04d", i + 1)
                    val totalPad = String.format(Locale.US, "%04d", total)
                    val file = captureStillJpeg("beam_${pad}_of_${totalPad}.jpg")
                    onSnapshotSaved(file, "Synced ${i + 1}/$total")
                }

                // Close camera viewfinder automatically at 100% completion
                enterCompletionView(
                    "100% Complete — $total Frame(s) Captured",
                    "Camera closed. Share the ZIP archive to Email/Google Drive or Upload & Unzip directly.",
                )
            } catch (e: CancellationException) {
                binding.statusDetailText.text = "Synced capture stopped."
            } catch (e: Exception) {
                binding.statusDetailText.text = "Synced capture error: ${e.message}"
            } finally {
                stopAllAutoCapture()
            }
        }
    }

    private fun stopAllAutoCapture() {
        airGapWatching.set(false)
        syncedJob?.cancel()
        syncedJob = null
        binding.autoToggleBtn.text = getString(R.string.btn_start_auto)
        binding.autoToggleBtn.setBackgroundColor(getColor(R.color.accent_green))
        binding.quickStopBtn.visibility = View.GONE
        updateActionButtons()
    }

    private suspend fun captureStillJpeg(fileName: String): File {
        val capture = imageCapture ?: throw IllegalStateException("Camera is not ready yet")
        val destFile = File(snapshotsDir, fileName)
        val outputOptions = ImageCapture.OutputFileOptions.Builder(destFile).build()

        return suspendCancellableCoroutine { cont ->
            capture.takePicture(
                outputOptions,
                ContextCompat.getMainExecutor(this),
                object : ImageCapture.OnImageSavedCallback {
                    override fun onImageSaved(outputFileResults: ImageCapture.OutputFileResults) {
                        if (cont.isActive) cont.resume(destFile)
                    }

                    override fun onError(exception: ImageCaptureException) {
                        if (cont.isActive) cont.resumeWithException(exception)
                    }
                },
            )
        }
    }

    private fun onSnapshotSaved(file: File, message: String) {
        synchronized(snapshots) {
            snapshots.add(file)
        }
        binding.root.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
        if (!binding.radioSynced.isChecked) {
            binding.topFramesText.text = "${snapshots.size} frames"
        }
        binding.statusDetailText.text = message
        updateActionButtons()
    }

    private fun updateActionButtons() {
        val count = snapshots.size
        binding.snapshotCountPill.text = "$count frame${if (count == 1) "" else "s"}"
        val hasSnaps = count > 0 && !isAutoRunning()
        binding.shareZipBtn.isEnabled = hasSnaps
        binding.shareLatestBtn.isEnabled = hasSnaps
        binding.uploadUnpackBtn.isEnabled = hasSnaps
        binding.completionShareZipBtn.isEnabled = count > 0
        binding.completionShareLatestBtn.isEnabled = count > 0
        binding.completionUploadBtn.isEnabled = count > 0
        binding.clearBtn.isEnabled = count > 0
    }

    private fun shareLatestFrame() {
        val latest = synchronized(snapshots) { snapshots.lastOrNull() } ?: return
        val uri = FileProvider.getUriForFile(this, "${packageName}.fileprovider", latest)
        val shareIntent = Intent(Intent.ACTION_SEND).apply {
            type = "image/jpeg"
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_SUBJECT, latest.name)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        startActivity(Intent.createChooser(shareIntent, "Share frame to Drive or Email"))
    }

    private fun exportAndShareZip() {
        if (snapshots.isEmpty()) return
        lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Bundling ${snapshots.size} frame(s) into ZIP..."
                val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
                val zipName = "light-beam-snapshots-$stamp.zip"
                val cacheZip = File(exportsDir, zipName)

                withContext(Dispatchers.IO) {
                    SnapshotZipExporter.buildZip(snapshots.toList(), cacheZip)
                    saveZipCopyToDownloads(cacheZip, zipName)
                }

                val uri = FileProvider.getUriForFile(this@MainActivity, "${packageName}.fileprovider", cacheZip)
                val shareIntent = Intent(Intent.ACTION_SEND).apply {
                    type = "application/zip"
                    putExtra(Intent.EXTRA_STREAM, uri)
                    putExtra(Intent.EXTRA_SUBJECT, zipName)
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                }
                binding.statusDetailText.text = "Saved $zipName to Downloads & opened Share Sheet."
                startActivity(Intent.createChooser(shareIntent, "Share light-beam ZIP to Drive or Email"))
            } catch (e: Exception) {
                binding.statusDetailText.text = "ZIP export failed: ${e.message}"
            }
        }
    }

    private fun saveZipCopyToDownloads(zipFile: File, displayName: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, displayName)
                put(MediaStore.Downloads.MIME_TYPE, "application/zip")
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
            if (uri != null) {
                contentResolver.openOutputStream(uri)?.use { out ->
                    zipFile.inputStream().use { input -> input.copyTo(out) }
                }
            }
        }
    }

    private fun uploadSnapshotsToUnpacker() {
        val rawUrl = binding.serverUrlInput.text.toString().trim()
        if (rawUrl.isEmpty()) {
            Toast.makeText(
                this,
                "Enter the Unpacker server URL in Advanced Controls first",
                Toast.LENGTH_LONG,
            ).show()
            return
        }
        if (snapshots.isEmpty()) return

        lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Uploading ${snapshots.size} frame(s)..."
                val tempZip = File(exportsDir, "upload_batch.zip")
                val summary = withContext(Dispatchers.IO) {
                    SnapshotZipExporter.buildZip(snapshots.toList(), tempZip)
                    syncClient.uploadSnapshotZipToUnpacker(rawUrl, tempZip)
                }
                val msg = "Unzipped! ${summary.restoredCount} file(s) restored " +
                    "(${summary.completeTransfers}/${summary.totalTransfers} complete)."
                binding.statusDetailText.text = msg
                binding.completionSubtitle.text = msg
            } catch (e: Exception) {
                binding.statusDetailText.text = "Upload failed: ${e.message}"
            }
        }
    }
}
