package com.lightbeam.capture

import android.Manifest
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.util.Size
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
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var cameraExecutor: ExecutorService

    private var imageCapture: ImageCapture? = null
    private var camera: Camera? = null

    private val stabilityDetector = StabilityDetector(
        changeThreshold = 6.0,
        stableThreshold = 3.5,
        stableFrames = 2,
    )
    private val syncClient = SenderSyncClient()

    private val snapshots = mutableListOf<File>()
    private val airGapWatching = AtomicBoolean(false)
    private val snapInFlight = AtomicBoolean(false)
    private var syncedJob: Job? = null

    private lateinit var snapshotsDir: File
    private lateinit var exportsDir: File

    private val cameraPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            if (granted) {
                startCamera()
            } else {
                binding.statusDetailText.text = "Camera permission is required to capture frames."
                Toast.makeText(this, "Camera permission denied", Toast.LENGTH_LONG).show()
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Keep the phone screen awake during long multi-file codebase transfers
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        cameraExecutor = Executors.newSingleThreadExecutor()
        snapshotsDir = File(cacheDir, "snapshots").apply { mkdirs() }
        exportsDir = File(cacheDir, "exports").apply { mkdirs() }

        loadSavedSettings()
        setupControls()

        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) ==
            PackageManager.PERMISSION_GRANTED
        ) {
            startCamera()
        } else {
            cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        stopAllAutoCapture()
        cameraExecutor.shutdown()
    }

    private fun loadSavedSettings() {
        val prefs = getSharedPreferences("light_beam_prefs", MODE_PRIVATE)
        binding.serverUrlInput.setText(prefs.getString("server_url", ""))
        binding.settleMsInput.setText(prefs.getString("settle_ms", "450"))
    }

    private fun saveSettings() {
        getSharedPreferences("light_beam_prefs", MODE_PRIVATE).edit()
            .putString("server_url", binding.serverUrlInput.text.toString().trim())
            .putString("settle_ms", binding.settleMsInput.text.toString().trim())
            .apply()
    }

    private fun setupControls() {
        // Tap-to-focus on the monitor inside the viewfinder
        binding.previewView.setOnTouchListener { view, event ->
            if (event.action == MotionEvent.ACTION_UP) {
                val cam = camera ?: return@setOnTouchListener false
                val point = binding.previewView.meteringPointFactory.createPoint(event.x, event.y)
                val action = FocusMeteringAction.Builder(point)
                    .setAutoCancelDuration(5, TimeUnit.SECONDS)
                    .build()
                cam.cameraControl.startFocusAndMetering(action)
                binding.liveStatusOverlay.text = "Focusing..."
                view.performClick()
            }
            true
        }

        binding.manualSnapBtn.setOnClickListener {
            lifecycleScope.launch {
                try {
                    val idx = snapshots.size + 1
                    val f = captureStillJpeg("manual_${String.format("%04d", idx)}.jpg")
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
            } else if (binding.radioSynced.isChecked) {
                startSyncedBeamCapture()
            } else {
                startAirGapWatch()
            }
        }

        binding.shareZipBtn.setOnClickListener {
            exportAndShareZip()
        }

        binding.uploadUnpackBtn.setOnClickListener {
            saveSettings()
            uploadSnapshotsToUnpacker()
        }

        binding.clearBtn.setOnClickListener {
            stopAllAutoCapture()
            snapshots.forEach { it.delete() }
            snapshots.clear()
            stabilityDetector.reset()
            updateActionButtons()
            binding.statusDetailText.text = "Cleared session snapshots."
            binding.liveStatusOverlay.text = "IDLE · 0 snapshots"
        }

        updateActionButtons()
    }

    private fun isAutoRunning(): Boolean =
        airGapWatching.get() || (syncedJob?.isActive == true)

    private fun startCamera() {
        val providerFuture = ProcessCameraProvider.getInstance(this)
        providerFuture.addListener({
            val cameraProvider = providerFuture.get()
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
                cameraProvider.unbindAll()
                camera = cameraProvider.bindToLifecycle(
                    this,
                    CameraSelector.DEFAULT_BACK_CAMERA,
                    preview,
                    imageCapture,
                    analyzer,
                )
                binding.liveStatusOverlay.text = "CAMERA READY · Tap monitor to focus"
            } catch (exc: Exception) {
                binding.statusDetailText.text = "Camera initialization failed: ${exc.message}"
            }
        }, ContextCompat.getMainExecutor(this))
    }

    private fun processAnalysisFrame(imageProxy: ImageProxy) {
        try {
            if (!airGapWatching.get() || snapInFlight.get()) return
            val yPlane = imageProxy.planes[0]
            val luma = stabilityDetector.sampleLumaPlane(
                yBuffer = yPlane.buffer,
                width = imageProxy.width,
                height = imageProxy.height,
                rowStride = yPlane.rowStride,
                pixelStride = yPlane.pixelStride,
            )
            val obs = stabilityDetector.observe(luma)
            runOnUiThread {
                val pct = ((obs.diffFromLastCapture / 30.0) * 100.0).toInt().coerceIn(0, 100)
                binding.meterBar.progress = pct
                binding.statusDetailText.text = String.format(
                    Locale.US,
                    "AIR-GAP WATCH · motion=%.1f diff=%.1f stable=%d/%d",
                    obs.motionMad,
                    obs.diffFromLastCapture,
                    obs.stableRun,
                    stabilityDetector.stableFrames,
                )
            }

            if (obs.shouldCapture && snapInFlight.compareAndSet(false, true)) {
                // Grab directly from the 1080p ImageAnalysis video stream (zero still-shutter lag!)
                try {
                    val bitmap = imageProxy.toBitmap()
                    val idx = snapshots.size + 1
                    val file = File(snapshotsDir, "stream_${String.format(Locale.US, "%04d", idx)}.jpg")
                    file.outputStream().use { out ->
                        bitmap.compress(Bitmap.CompressFormat.JPEG, 90, out)
                    }
                    bitmap.recycle()
                    runOnUiThread {
                        onSnapshotSaved(file, "Stream frame #$idx")
                    }
                } catch (e: Exception) {
                    runOnUiThread {
                        binding.statusDetailText.text = "Stream grab error: ${e.message}"
                    }
                } finally {
                    snapInFlight.set(false)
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
        binding.liveStatusOverlay.text = "AIR-GAP AUTO · Watching monitor..."
    }

    private fun startSyncedBeamCapture() {
        val rawUrl = binding.serverUrlInput.text.toString().trim()
        if (rawUrl.isEmpty()) {
            Toast.makeText(this, "Enter the Sender Server URL first", Toast.LENGTH_SHORT).show()
            return
        }
        val settleMs = (binding.settleMsInput.text.toString().toLongOrNull() ?: 450L)
            .coerceIn(150L, 5000L)

        binding.autoToggleBtn.text = getString(R.string.btn_stop)
        binding.autoToggleBtn.setBackgroundColor(getColor(R.color.accent_red))

        syncedJob = lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Connecting to $rawUrl..."
                val manifest = withContext(Dispatchers.IO) {
                    syncClient.fetchManifest(rawUrl)
                }
                withContext(Dispatchers.IO) {
                    syncClient.pauseSender(rawUrl)
                }

                val total = manifest.totalFrames
                binding.liveStatusOverlay.text =
                    "SYNCED BEAM · 0 / $total (${manifest.sourceFileCount} files)"

                for (i in 0 until total) {
                    val info = manifest.frames.getOrNull(i)
                    val label = info?.let {
                        "${it.encodedPath} (${it.frameIndex + 1}/${it.totalFileFrames})"
                    } ?: "frame ${i + 1}/$total"

                    binding.statusDetailText.text = "Stepping ${i + 1}/$total: $label"
                    binding.meterBar.progress = (((i + 1) * 100) / maxOf(1, total))

                    withContext(Dispatchers.IO) {
                        syncClient.jumpToFrame(rawUrl, i)
                    }
                    delay(settleMs)

                    val pad = String.format(Locale.US, "%04d", i + 1)
                    val totalPad = String.format(Locale.US, "%04d", total)
                    val file = captureStillJpeg("beam_${pad}_of_${totalPad}.jpg")
                    onSnapshotSaved(file, "Synced ${i + 1}/$total · $label")
                }

                binding.statusDetailText.text =
                    "Complete! Captured all $total frame(s). Tap 'Share ZIP' or 'Upload & Unzip'."
                binding.liveStatusOverlay.text = "DONE · ${snapshots.size} snapshots"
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
        updateActionButtons()
    }

    private suspend fun captureStillJpeg(fileName: String): File {
        val capture = imageCapture
            ?: throw IllegalStateException("Camera is not ready yet")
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
        snapshots.add(file)
        binding.root.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
        binding.flashBorder.visibility = View.VISIBLE
        binding.flashBorder.postDelayed({ binding.flashBorder.visibility = View.INVISIBLE }, 200L)
        binding.liveStatusOverlay.text = message
        updateActionButtons()
    }

    private fun updateActionButtons() {
        val count = snapshots.size
        binding.snapshotCountPill.text = "$count snapshot${if (count == 1) "" else "s"}"
        val hasSnaps = count > 0 && !isAutoRunning()
        binding.shareZipBtn.isEnabled = hasSnaps
        binding.uploadUnpackBtn.isEnabled = hasSnaps
        binding.clearBtn.isEnabled = count > 0
    }

    private fun exportAndShareZip() {
        if (snapshots.isEmpty()) return
        lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Bundling ${snapshots.size} snapshot(s) into ZIP..."
                val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
                val zipName = "light-beam-snapshots-$stamp.zip"
                val cacheZip = File(exportsDir, zipName)

                withContext(Dispatchers.IO) {
                    SnapshotZipExporter.buildZip(snapshots.toList(), cacheZip)
                    saveZipCopyToDownloads(cacheZip, zipName)
                }

                val uri = FileProvider.getUriForFile(
                    this@MainActivity,
                    "${packageName}.fileprovider",
                    cacheZip,
                )
                val shareIntent = Intent(Intent.ACTION_SEND).apply {
                    type = "application/zip"
                    putExtra(Intent.EXTRA_STREAM, uri)
                    putExtra(Intent.EXTRA_SUBJECT, zipName)
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                }
                binding.statusDetailText.text = "Saved $zipName to Downloads & opened Share Sheet."
                startActivity(Intent.createChooser(shareIntent, "Share light-beam Snapshots ZIP"))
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
                "Enter the Receiver/Unpacker server URL first (e.g. http://192.168.1.20:8765)",
                Toast.LENGTH_LONG,
            ).show()
            return
        }
        if (snapshots.isEmpty()) return

        lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Packaging & uploading ${snapshots.size} snapshot(s)..."
                val tempZip = File(exportsDir, "upload_batch.zip")
                val summary = withContext(Dispatchers.IO) {
                    SnapshotZipExporter.buildZip(snapshots.toList(), tempZip)
                    syncClient.uploadSnapshotZipToUnpacker(rawUrl, tempZip)
                }
                binding.statusDetailText.text =
                    "Unzipped! ${summary.restoredCount} file(s) restored " +
                        "(${summary.completeTransfers}/${summary.totalTransfers} complete transfers)."
            } catch (e: Exception) {
                binding.statusDetailText.text = "Upload failed: ${e.message}"
            }
        }
    }
}
