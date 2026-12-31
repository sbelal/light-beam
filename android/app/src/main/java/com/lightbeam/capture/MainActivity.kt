package com.lightbeam.capture

import android.Manifest
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.MediaStore
import android.util.Size
import android.view.GestureDetector
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.LinearLayout
import android.widget.SeekBar
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.camera.core.Camera
import androidx.camera.core.CameraInfo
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
import androidx.camera.video.FileOutputOptions
import androidx.camera.video.Quality
import androidx.camera.video.QualitySelector
import androidx.camera.video.Recorder
import androidx.camera.video.Recording
import androidx.camera.video.VideoCapture
import androidx.camera.video.VideoRecordEvent
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.lifecycle.lifecycleScope
import com.lightbeam.capture.databinding.ActivityMainBinding
import kotlinx.coroutines.Dispatchers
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
import java.util.concurrent.atomic.AtomicLong
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlin.math.abs

class MainActivity : AppCompatActivity() {

    private companion object {
        const val MODE_STREAM = 0
        const val MODE_VIDEO = 1
        const val AUTO_FOCUS_COOLDOWN_MS = 2500L
    }

    private lateinit var binding: ActivityMainBinding
    private lateinit var cameraExecutor: ExecutorService
    private lateinit var diskSpooler: DiskFrameSpooler
    private val mainHandler = Handler(Looper.getMainLooper())

    private var cameraProvider: ProcessCameraProvider? = null
    private var imageCapture: ImageCapture? = null
    private var videoCapture: VideoCapture<Recorder>? = null
    private var activeRecording: Recording? = null
    private var camera: Camera? = null

    private var availableCameras: List<CameraInfo> = emptyList()
    private var selectedCameraIdx: Int = 0
    private var suppressLensSpinnerEvent = false

    // High-FPS motion/change filter feeding the off-thread disk spooler
    private val stabilityDetector = StabilityDetector(
        changeThreshold = 1.6,
        stableThreshold = 999.0,
        stableFrames = 1,
    )
    private val liveSession = LightBeamCore.LightBeamLiveSession()
    private val syncClient = SenderSyncClient()

    private val snapshots = mutableListOf<File>()
    private var liveAssembledFiles: List<LightBeamCore.AssembledFile>? = null
    private var liveRestoredZipFile: File? = null
    private var recordedVideoFile: File? = null

    private val streamingActive = AtomicBoolean(false)
    private val videoRecordingActive = AtomicBoolean(false)
    private val keepSnapshots = AtomicBoolean(false)
    private var cameraActive = false
    private var startAutoAfterCameraReady = false
    private var drawerOpen = false
    private var inCompletionMode = false

    // Stabilized autofocus & AF-L controller (mirrors /capture)
    private var focusLocked = false
    private var initialFocusDone = false
    private var lastAutoFocusMs = 0L
    private var focusTargetX = 0.5f
    private var focusTargetY = 0.5f
    private var consecutiveBlurScans = 0
    private var focusRingHideRunnable: Runnable? = null

    // Live pipeline telemetry
    private val analyzedCount = AtomicInteger(0)
    private val discardedNonQr = AtomicInteger(0)
    private val discardedDup = AtomicInteger(0)
    private val captureStartedMs = AtomicLong(0L)
    private val lastSpooledMs = AtomicLong(0L)
    private val lastProbeMs = AtomicLong(0L)

    private lateinit var spoolDir: File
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
        spoolDir = File(cacheDir, "spool").apply { mkdirs() }
        snapshotsDir = File(cacheDir, "snapshots").apply { mkdirs() }
        exportsDir = File(cacheDir, "exports").apply { mkdirs() }

        diskSpooler = DiskFrameSpooler(
            spoolDir = spoolDir,
            onFrameDecoded = { spooled, scan, probeOnly ->
                handleDecodedFrame(spooled, scan, probeOnly)
            },
            onDrainFinished = {
                runOnUiThread {
                    if (liveAssembledFiles == null && !streamingActive.get()) {
                        binding.statusDetailText.text =
                            "Finished draining disk spool (${analyzedCount.get()} frames analyzed)."
                        updateActionButtons()
                    }
                }
            },
        )
        binding.engineBadge.text = "ZXING ×${diskSpooler.workerCount}"

        loadSavedSettings()
        setupSpinnersAndControls()
        applyOrientationLayout(resources.configuration.orientation)
        enterViewfinderMode(showStartCover = true)
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        applyOrientationLayout(newConfig.orientation)
    }

    private fun applyOrientationLayout(orientation: Int) {
        val isLandscape = orientation == Configuration.ORIENTATION_LANDSCAPE
        val dp = resources.displayMetrics.density
        binding.viewfinderContainer.orientation =
            if (isLandscape) LinearLayout.HORIZONTAL else LinearLayout.VERTICAL

        val previewLp = binding.previewContainer.layoutParams as LinearLayout.LayoutParams
        val topLp = binding.topProgressHud.layoutParams as LinearLayout.LayoutParams
        val bottomLp = binding.bottomBar.layoutParams as LinearLayout.LayoutParams

        if (isLandscape) {
            // Mirror /capture landscape layout: edge-free viewfinder center + dedicated right-hand rail
            topLp.width = (92 * dp).toInt()
            topLp.height = LinearLayout.LayoutParams.MATCH_PARENT
            binding.topProgressHud.setPadding((6 * dp).toInt(), (8 * dp).toInt(), (6 * dp).toInt(), (8 * dp).toInt())
            binding.topPctText.textSize = 20f
            binding.meterBar.layoutParams = (binding.meterBar.layoutParams as LinearLayout.LayoutParams).apply {
                width = (72 * dp).toInt()
            }

            previewLp.width = 0
            previewLp.height = LinearLayout.LayoutParams.MATCH_PARENT
            previewLp.weight = 1f

            bottomLp.width = (86 * dp).toInt()
            bottomLp.height = LinearLayout.LayoutParams.MATCH_PARENT
            binding.bottomBar.orientation = LinearLayout.VERTICAL
            binding.bottomBar.gravity = Gravity.CENTER_HORIZONTAL
            binding.bottomBar.setPadding((6 * dp).toInt(), (10 * dp).toInt(), (6 * dp).toInt(), (10 * dp).toInt())
            binding.swipeCueText.visibility = View.GONE
        } else {
            topLp.width = LinearLayout.LayoutParams.MATCH_PARENT
            topLp.height = LinearLayout.LayoutParams.WRAP_CONTENT
            binding.topProgressHud.setPadding((14 * dp).toInt(), (8 * dp).toInt(), (14 * dp).toInt(), (8 * dp).toInt())
            binding.topPctText.textSize = 26f
            binding.meterBar.layoutParams = (binding.meterBar.layoutParams as LinearLayout.LayoutParams).apply {
                width = (200 * dp).toInt()
            }

            previewLp.width = LinearLayout.LayoutParams.MATCH_PARENT
            previewLp.height = 0
            previewLp.weight = 1f

            bottomLp.width = LinearLayout.LayoutParams.MATCH_PARENT
            bottomLp.height = LinearLayout.LayoutParams.WRAP_CONTENT
            binding.bottomBar.orientation = LinearLayout.HORIZONTAL
            binding.bottomBar.gravity = Gravity.CENTER_VERTICAL
            binding.bottomBar.setPadding((14 * dp).toInt(), (10 * dp).toInt(), (14 * dp).toInt(), (10 * dp).toInt())
            binding.swipeCueText.visibility = View.VISIBLE
        }

        binding.topProgressHud.layoutParams = topLp
        binding.previewContainer.layoutParams = previewLp
        binding.bottomBar.layoutParams = bottomLp
    }

    override fun onDestroy() {
        super.onDestroy()
        stopAllCapture(clearSpool = true)
        stopCameraHardware()
        diskSpooler.shutdown()
        cameraExecutor.shutdown()
    }

    private fun loadSavedSettings() {
        val prefs = getSharedPreferences("light_beam_prefs", MODE_PRIVATE)
        binding.serverUrlInput.setText(prefs.getString("server_url", ""))
    }

    private fun saveSettings() {
        getSharedPreferences("light_beam_prefs", MODE_PRIVATE).edit()
            .putString("server_url", binding.serverUrlInput.text.toString().trim())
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
        stopAllCapture(clearSpool = liveAssembledFiles != null)
        stopCameraHardware()
        inCompletionMode = true
        binding.viewfinderStage.visibility = View.GONE
        binding.completionView.visibility = View.VISIBLE
        binding.completionTitle.text = title
        binding.completionSubtitle.text = subtitle
        updateActionButtons()
    }

    private fun setAlignmentVisual(feedback: AlignmentFeedback) {
        if (!cameraActive || inCompletionMode) return
        binding.alignmentBorder.visibility = View.VISIBLE
        when (feedback.level) {
            "ok" -> {
                binding.alignmentBorder.setBackgroundResource(R.drawable.viewfinder_border)
                binding.centerCoachText.visibility = View.GONE
            }
            "warn" -> {
                binding.alignmentBorder.setBackgroundResource(R.drawable.viewfinder_border_yellow)
                binding.centerCoachText.setBackgroundColor(Color.parseColor("#8078350F"))
                binding.centerCoachText.setTextColor(Color.parseColor("#F0FEF3C7"))
                binding.centerCoachText.text = feedback.text
                binding.centerCoachText.visibility = View.VISIBLE
            }
            else -> {
                binding.alignmentBorder.setBackgroundResource(R.drawable.viewfinder_border_red)
                binding.centerCoachText.setBackgroundColor(Color.parseColor("#807F1D1D"))
                binding.centerCoachText.setTextColor(Color.parseColor("#F0FEE2E2"))
                binding.centerCoachText.text = feedback.text
                binding.centerCoachText.visibility = View.VISIBLE
            }
        }
    }

    private fun showFocusReticle(x: Float, y: Float) {
        val ring = binding.focusRing
        ring.x = x - ring.width / 2f
        ring.y = y - ring.height / 2f
        ring.visibility = View.VISIBLE
        focusRingHideRunnable?.let { mainHandler.removeCallbacks(it) }
        val r = Runnable { ring.visibility = View.GONE }
        focusRingHideRunnable = r
        mainHandler.postDelayed(r, 1100L)
    }

    private fun updateFocusStatusUi(note: String? = null) {
        binding.focusLockBtn.text = getString(
            if (focusLocked) R.string.btn_unlock_focus else R.string.btn_lock_focus
        )
        binding.focusStatusText.text = note ?: when {
            !cameraActive -> "AF: Idle"
            focusLocked -> "AF: Locked (AF-L)"
            else -> "AF: Continuous"
        }
    }

    private fun triggerFocusAtNormalized(nx: Float, ny: Float, lockAfter: Boolean, reason: String) {
        val cam = camera ?: return
        val pv = binding.previewView
        if (pv.width <= 0 || pv.height <= 0) return
        val cx = nx.coerceIn(0.05f, 0.95f)
        val cy = ny.coerceIn(0.05f, 0.95f)
        focusTargetX = cx
        focusTargetY = cy
        lastAutoFocusMs = SystemClock.elapsedRealtime()
        focusLocked = lockAfter

        val pt = pv.meteringPointFactory.createPoint(cx * pv.width, cy * pv.height)
        val builder = FocusMeteringAction.Builder(pt, FocusMeteringAction.FLAG_AF or FocusMeteringAction.FLAG_AE)
        if (lockAfter) {
            builder.disableAutoCancel()
        } else {
            builder.setAutoCancelDuration(3, TimeUnit.SECONDS)
        }
        cam.cameraControl.startFocusAndMetering(builder.build())
        updateFocusStatusUi(if (lockAfter) "AF: Locked ($reason)" else "AF: Focusing ($reason)...")
    }

    private fun setFocusLock(lock: Boolean) {
        val cam = camera ?: return
        if (lock) {
            triggerFocusAtNormalized(focusTargetX, focusTargetY, lockAfter = true, reason = "AF-L")
        } else {
            focusLocked = false
            cam.cameraControl.cancelFocusAndMetering()
            updateFocusStatusUi("AF: Continuous")
        }
    }

    private fun maybeAutoFocusOnBoundaries(validTiles: Int, hasContrast: Boolean) {
        if (!cameraActive || !binding.autoFocusCheck.isChecked) return
        val now = SystemClock.elapsedRealtime()

        if (validTiles == 0 && hasContrast) {
            consecutiveBlurScans++
        } else if (validTiles > 0) {
            consecutiveBlurScans = 0
        }

        if (binding.autoLockCheck.isChecked && !focusLocked && validTiles >= 4 &&
            (now - lastAutoFocusMs) >= 700L
        ) {
            setFocusLock(true)
            return
        }

        if (focusLocked) {
            if (consecutiveBlurScans >= 10 && (now - lastAutoFocusMs) >= 4000L) {
                consecutiveBlurScans = 0
                triggerFocusAtNormalized(focusTargetX, focusTargetY, lockAfter = false, reason = "re-acquire")
            }
            return
        }

        if (!initialFocusDone && hasContrast && validTiles == 0 &&
            (now - lastAutoFocusMs) >= AUTO_FOCUS_COOLDOWN_MS
        ) {
            initialFocusDone = true
            triggerFocusAtNormalized(focusTargetX, focusTargetY, lockAfter = false, reason = "center target")
            return
        }

        if (consecutiveBlurScans >= 8 && (now - lastAutoFocusMs) >= 4000L) {
            consecutiveBlurScans = 0
            triggerFocusAtNormalized(focusTargetX, focusTargetY, lockAfter = false, reason = "blur recovery")
        }
    }

    private fun setupSpinnersAndControls() {
        val modes = listOf(
            "High-Speed Stream (Disk Spool + Live Decode)",
            "Record Raw Video (.mp4 for offline unpack)",
        )
        binding.modeSpinner.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            modes,
        )
        binding.modeSpinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, pos: Int, id: Long) {
                if (cameraActive && !isAnyCaptureRunning()) {
                    bindCameraUseCases()
                }
            }
            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }
        binding.keepSnapsCheck.setOnCheckedChangeListener { _, checked ->
            keepSnapshots.set(checked)
        }

        binding.lensSpinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, pos: Int, id: Long) {
                if (suppressLensSpinnerEvent || pos == selectedCameraIdx) return
                selectedCameraIdx = pos
                if (cameraActive) {
                    bindCameraUseCases()
                }
            }
            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }

        binding.zoomSeekBar.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                if (!fromUser) return
                val linear = progress / 100f
                camera?.cameraControl?.setLinearZoom(linear)
                val ratio = camera?.cameraInfo?.zoomState?.value?.zoomRatio ?: (1f + linear * 3f)
                binding.zoomLabel.text = String.format(Locale.US, "%.1f×", ratio)
            }
            override fun onStartTrackingTouch(seekBar: SeekBar?) {}
            override fun onStopTrackingTouch(seekBar: SeekBar?) {}
        })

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
                    val pv = binding.previewView
                    if (pv.width <= 0 || pv.height <= 0) return false
                    showFocusReticle(e.x, e.y)
                    val nx = (e.x / pv.width).coerceIn(0.05f, 0.95f)
                    val ny = (e.y / pv.height).coerceIn(0.05f, 0.95f)
                    triggerFocusAtNormalized(
                        nx,
                        ny,
                        lockAfter = false,
                        reason = "tap ${(nx * 100).toInt()}%,${(ny * 100).toInt()}%",
                    )
                    return true
                }
            },
        )

        binding.previewView.setOnTouchListener { view, event ->
            swipeDetector.onTouchEvent(event)
            if (event.action == MotionEvent.ACTION_UP) view.performClick()
            true
        }

        binding.heroStartBtn.setOnClickListener { beginCaptureFlow() }
        binding.gearBtn.setOnClickListener { setDrawerOpen(!drawerOpen) }
        binding.swipeCueText.setOnClickListener { setDrawerOpen(true) }
        binding.closeDrawerBtn.setOnClickListener { setDrawerOpen(false) }
        binding.drawerBackdrop.setOnClickListener { setDrawerOpen(false) }
        binding.quickStopBtn.setOnClickListener { stopAllCapture(clearSpool = false) }

        binding.refocusBtn.setOnClickListener {
            triggerFocusAtNormalized(focusTargetX, focusTargetY, lockAfter = false, reason = "manual")
        }
        binding.focusLockBtn.setOnClickListener { setFocusLock(!focusLocked) }

        binding.manualSnapBtn.setOnClickListener {
            lifecycleScope.launch {
                try {
                    val idx = snapshots.size + 1
                    val f = captureStillJpeg("manual_${String.format(Locale.US, "%04d", idx)}.jpg")
                    onSnapshotSaved(f, "Manual snap #$idx")
                    // Also feed manual snap into live decoder
                    withContext(Dispatchers.IO) {
                        val scan = QrFrameDecoder.decodeJpegFile(f)
                        if (scan != null) {
                            handleDecodedFrame(
                                SpooledFrame(0, f, scan.width, scan.height, f.length(), true),
                                scan,
                                probeOnly = false,
                            )
                        }
                    }
                } catch (e: Exception) {
                    binding.statusDetailText.text = "Snap failed: ${e.message}"
                }
            }
        }

        binding.autoToggleBtn.setOnClickListener {
            saveSettings()
            if (isAnyCaptureRunning()) {
                stopAllCapture(clearSpool = false)
            } else {
                beginCaptureFlow()
            }
        }

        binding.doneViewBtn.setOnClickListener {
            val verified = liveAssembledFiles
            val title = when {
                verified != null -> "100% Complete — ${verified.size} File(s) Verified"
                recordedVideoFile != null -> "Video Recorded"
                else -> "Capture Paused (${snapshots.size} snap(s))"
            }
            enterCompletionView(
                title,
                "Camera closed. Save, email, or upload your files to Google Drive below.",
            )
        }

        // Verified Restored ZIP export actions
        binding.drawerSaveRestoredBtn.setOnClickListener { saveVerifiedZipToDownloads() }
        binding.completionSaveRestoredBtn.setOnClickListener { saveVerifiedZipToDownloads() }
        binding.drawerShareRestoredBtn.setOnClickListener { shareVerifiedZip(target = "share") }
        binding.completionShareRestoredBtn.setOnClickListener { shareVerifiedZip(target = "share") }
        binding.completionEmailRestoredBtn.setOnClickListener { shareVerifiedZip(target = "email") }
        binding.completionDriveRestoredBtn.setOnClickListener { shareVerifiedZip(target = "drive") }

        // Recorded Video export actions
        binding.drawerSaveVideoBtn.setOnClickListener { saveRecordedVideoToMovies() }
        binding.completionSaveVideoBtn.setOnClickListener { saveRecordedVideoToMovies() }
        binding.drawerShareVideoBtn.setOnClickListener { shareRecordedVideo() }
        binding.completionShareVideoBtn.setOnClickListener { shareRecordedVideo() }

        // Snapshots & Server Unpack actions
        binding.shareZipBtn.setOnClickListener { exportAndShareZip() }
        binding.completionShareZipBtn.setOnClickListener { exportAndShareZip() }
        binding.shareLatestBtn.setOnClickListener { shareLatestFrame() }
        binding.completionShareLatestBtn.setOnClickListener { shareLatestFrame() }
        binding.completionShareAllBtn.setOnClickListener { shareAllFrames() }
        binding.uploadUnpackBtn.setOnClickListener {
            saveSettings()
            uploadSnapshotsToUnpacker()
        }
        binding.completionUploadBtn.setOnClickListener {
            saveSettings()
            uploadSnapshotsToUnpacker()
        }

        binding.clearBtn.setOnClickListener { resetSession() }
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
        stopAllCapture(clearSpool = true)
        liveSession.reset()
        liveAssembledFiles = null
        liveRestoredZipFile?.delete()
        liveRestoredZipFile = null
        recordedVideoFile?.delete()
        recordedVideoFile = null
        synchronized(snapshots) {
            snapshots.forEach { it.delete() }
            snapshots.clear()
        }
        stabilityDetector.reset()
        analyzedCount.set(0)
        discardedNonQr.set(0)
        discardedDup.set(0)
        captureStartedMs.set(0L)
        binding.topPctText.text = "0%"
        binding.topFramesText.text = "0 / ?"
        binding.meterBar.progress = 0
        binding.missingFramesText.visibility = View.GONE
        binding.statusDetailText.text = "Session reset."
        updateActionButtons()
    }

    private fun beginCaptureFlow() {
        if (liveAssembledFiles != null && binding.modeSpinner.selectedItemPosition == MODE_STREAM) {
            enterCompletionView(
                "100% Complete — ${liveAssembledFiles!!.size} File(s) Verified",
                "Verified archive is ready below, or tap New Capture to start a fresh transfer.",
            )
            return
        }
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
        if (isAnyCaptureRunning()) return
        if (binding.modeSpinner.selectedItemPosition == MODE_VIDEO) {
            startRawVideoRecording()
        } else {
            startHighSpeedStreamCapture()
        }
    }

    private fun isAnyCaptureRunning(): Boolean =
        streamingActive.get() || videoRecordingActive.get()

    private fun startCameraAndMaybeCapture() {
        val providerFuture = ProcessCameraProvider.getInstance(this)
        providerFuture.addListener({
            val provider = providerFuture.get()
            cameraProvider = provider
            populateLensSpinner(provider)
            bindCameraUseCases()
        }, ContextCompat.getMainExecutor(this))
    }

    private fun populateLensSpinner(provider: ProcessCameraProvider) {
        val infos = provider.availableCameraInfos
        if (infos.isEmpty()) return
        availableCameras = infos
        val labels = infos.mapIndexed { idx, info ->
            val facing = when (info.lensFacing) {
                CameraSelector.LENS_FACING_BACK -> "Back"
                CameraSelector.LENS_FACING_FRONT -> "Front"
                else -> "External"
            }
            "$facing Camera #${idx + 1}"
        }
        // Default to first back camera
        val firstBack = infos.indexOfFirst { it.lensFacing == CameraSelector.LENS_FACING_BACK }
        if (selectedCameraIdx !in infos.indices) {
            selectedCameraIdx = if (firstBack >= 0) firstBack else 0
        }
        suppressLensSpinnerEvent = true
        binding.lensSpinner.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            labels,
        )
        binding.lensSpinner.setSelection(selectedCameraIdx, false)
        suppressLensSpinnerEvent = false
    }

    private fun bindCameraUseCases() {
        val provider = cameraProvider ?: return
        val selector = if (selectedCameraIdx in availableCameras.indices) {
            availableCameras[selectedCameraIdx].cameraSelector
        } else {
            CameraSelector.DEFAULT_BACK_CAMERA
        }

        val preview = Preview.Builder().build().also {
            it.setSurfaceProvider(binding.previewView.surfaceProvider)
        }

        imageCapture = ImageCapture.Builder()
            .setCaptureMode(ImageCapture.CAPTURE_MODE_MINIMIZE_LATENCY)
            .setJpegQuality(90)
            .build()

        val recorder = Recorder.Builder()
            .setQualitySelector(QualitySelector.from(Quality.FHD))
            .build()
        videoCapture = VideoCapture.withOutput(recorder)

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
            val isVideoMode = binding.modeSpinner.selectedItemPosition == MODE_VIDEO
            camera = if (isVideoMode) {
                // Bind <=3 surfaces so LIMITED/LEGACY Camera2 devices never fail surface combination
                try {
                    provider.bindToLifecycle(this, selector, preview, videoCapture, analyzer)
                } catch (_: IllegalArgumentException) {
                    provider.bindToLifecycle(this, selector, preview, videoCapture)
                }
            } else {
                provider.bindToLifecycle(this, selector, preview, imageCapture, analyzer)
            }
            cameraActive = true
            focusLocked = false
            initialFocusDone = false
            consecutiveBlurScans = 0
            focusTargetX = 0.5f
            focusTargetY = 0.5f

            // Reset accidental digital zoom to 1.0x matching /capture
            camera?.cameraControl?.setLinearZoom(0f)
            binding.zoomSeekBar.progress = 0
            binding.zoomLabel.text = "1.0×"
            updateFocusStatusUi("AF: Continuous")

            enterViewfinderMode(showStartCover = false)
            setAlignmentVisual(
                AlignmentCoach.computeAlignmentFeedback(emptyList(), 1920, 1080, 0, hasContrast = false)
            )

            // Gentle initial focus on stationary center face anchor
            binding.previewView.post {
                triggerFocusAtNormalized(0.5f, 0.5f, lockAfter = false, reason = "center target")
            }

            if (startAutoAfterCameraReady) {
                startAutoAfterCameraReady = false
                launchSelectedCaptureMode()
            }
        } catch (exc: Exception) {
            binding.heroSubText.text = "Camera failed: ${exc.message}"
            binding.statusDetailText.text = "Camera initialization failed: ${exc.message}"
        }
    }

    private fun stopCameraHardware() {
        activeRecording?.stop()
        activeRecording = null
        cameraProvider?.unbindAll()
        camera = null
        imageCapture = null
        videoCapture = null
        cameraActive = false
        focusLocked = false
        updateFocusStatusUi("AF: Idle")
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
            val now = SystemClock.elapsedRealtime()

            if (streamingActive.get()) {
                val obs = stabilityDetector.observe(luma)
                val elapsedSinceLast = now - lastSpooledMs.get()
                if (obs.shouldCapture || elapsedSinceLast >= 95L) {
                    val bmp = imageProxy.toBitmap()
                    if (diskSpooler.spoolBitmap(bmp, hasQrContrast)) {
                        lastSpooledMs.set(now)
                    }
                }
            } else if (!inCompletionMode && (now - lastProbeMs.get()) >= 260L) {
                // Alignment & autofocus probe while idle or recording raw video
                lastProbeMs.set(now)
                diskSpooler.probeBitmap(imageProxy.toBitmap(), hasQrContrast)
            }
        } finally {
            imageProxy.close()
        }
    }

    private fun handleDecodedFrame(spooled: SpooledFrame, scan: FrameScanResult, probeOnly: Boolean) {
        if (inCompletionMode) return

        if (probeOnly) {
            var validTiles = 0
            for (txt in scan.texts) {
                try {
                    LightBeamCore.unpackTile(LightBeamCore.b45decode(txt.trim()))
                    validTiles++
                } catch (_: Exception) {}
            }
            val fb = AlignmentCoach.computeAlignmentFeedback(
                scan.boxes, scan.width, scan.height, validTiles, spooled.hasContrast, scan.isColor
            )
            runOnUiThread {
                setAlignmentVisual(fb)
                maybeAutoFocusOnBoundaries(validTiles, spooled.hasContrast)
            }
            return
        }

        analyzedCount.incrementAndGet()
        val res = liveSession.ingestQrTexts(scan.texts)
        val fb = AlignmentCoach.computeAlignmentFeedback(
            scan.boxes, scan.width, scan.height, res.validTiles, spooled.hasContrast, scan.isColor
        )

        val isUseful = res.newTiles > 0 || res.newlyRecoveredCount > 0
        if (res.validTiles == 0) {
            discardedNonQr.incrementAndGet()
        } else if (!isUseful) {
            discardedDup.incrementAndGet()
        }

        // Optionally preserve a JPEG snapshot copy ONLY for frames that contributed new QR tiles
        if (isUseful && keepSnapshots.get() && spooled.file.isFile) {
            try {
                val idx = synchronized(snapshots) { snapshots.size + 1 }
                val snapFile = File(snapshotsDir, "frame_${String.format(Locale.US, "%04d", idx)}.jpg")
                spooled.file.copyTo(snapFile, overwrite = true)
                synchronized(snapshots) { snapshots.add(snapFile) }
            } catch (_: Exception) {}
        }

        val sum = res.summary
        runOnUiThread {
            if (inCompletionMode) return@runOnUiThread
            setAlignmentVisual(fb)
            maybeAutoFocusOnBoundaries(res.validTiles, spooled.hasContrast)

            if (isUseful) {
                binding.root.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            }

            if (sum.totalSource > 0) {
                val pct = ((sum.capturedSource * 100) / sum.totalSource).coerceIn(0, 100)
                binding.topPctText.text = "$pct%"
                binding.topFramesText.text = "${sum.capturedSource} / ${sum.totalSource}"
                binding.meterBar.progress = pct
                val repNote = if (sum.repairFramesReceived > 0) {
                    " (+${sum.repairFramesReceived} repair, ${sum.recoveredViaRepair} repaired)"
                } else ""
                val modeTag = if (scan.isColor) "color" else "mono"
                binding.statusDetailText.text =
                    "${sum.capturedSource}/${sum.totalSource} frames$repNote · ${scan.elapsedMs}ms ($modeTag)"
                val missing = sum.batches.flatMap { it.missingFrames }.take(12)
                if (sum.isComplete) {
                    binding.missingFramesText.visibility = View.GONE
                } else if (missing.isNotEmpty()) {
                    val more = if (sum.totalSource - sum.capturedSource > 12) " ..." else ""
                    binding.missingFramesText.text = "Missing: #${missing.joinToString(", #")}$more"
                    binding.missingFramesText.visibility = View.VISIBLE
                }
            } else if (res.newTiles > 0) {
                binding.topFramesText.text = "${sum.tilesAccepted} tiles"
                binding.statusDetailText.text =
                    "Accumulating partial QR tiles (${sum.tilesAccepted} valid CRC-32 tiles)..."
            }

            updatePipelineStatsText()

            if (sum.isComplete && liveAssembledFiles == null) {
                onTransferComplete()
            }
        }
    }

    private fun onTransferComplete() {
        streamingActive.set(false)
        diskSpooler.clearAll()
        binding.topPctText.text = "100%"
        binding.meterBar.progress = 100
        binding.statusDetailText.text = "100% captured! Verifying SHA-256 checksums on device..."

        lifecycleScope.launch {
            try {
                val (files, zipFile) = withContext(Dispatchers.IO) {
                    val assembled = liveSession.assembleFiles()
                    val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
                    val outZip = File(exportsDir, "light-beam-verified-$stamp.zip")
                    LightBeamCore.writeVerifiedZip(assembled, outZip)
                    assembled to outZip
                }
                liveAssembledFiles = files
                liveRestoredZipFile = zipFile
                binding.statusDetailText.text =
                    "Complete! Verified ${files.size} file(s) with SHA-256 on device."
                enterCompletionView(
                    "100% Complete — ${files.size} File(s) Verified",
                    "SHA-256 checksums passed on device. Save, email, or upload your verified archive to Google Drive.",
                )
            } catch (e: Exception) {
                binding.statusDetailText.text = "On-device assembly error: ${e.message}"
                updateActionButtons()
            }
        }
    }

    private fun startHighSpeedStreamCapture() {
        stabilityDetector.reset()
        if (captureStartedMs.get() == 0L) captureStartedMs.set(SystemClock.elapsedRealtime())
        streamingActive.set(true)
        diskSpooler.startSpooling()
        binding.autoToggleBtn.text = getString(R.string.btn_stop)
        binding.autoToggleBtn.setBackgroundColor(getColor(R.color.accent_red))
        binding.quickStopBtn.visibility = View.VISIBLE
        binding.statusDetailText.text = "Spooling camera to disk + parallel ZXing decoders..."
        updateActionButtons()
    }

    private fun startRawVideoRecording() {
        val vc = videoCapture ?: run {
            binding.statusDetailText.text = "Video capture unavailable on this device."
            return
        }
        val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
        val outFile = File(exportsDir, "light-beam-recording-$stamp.mp4")
        recordedVideoFile?.delete()
        recordedVideoFile = outFile

        val outputOpts = FileOutputOptions.Builder(outFile).build()
        videoRecordingActive.set(true)
        binding.autoToggleBtn.text = getString(R.string.btn_stop)
        binding.autoToggleBtn.setBackgroundColor(getColor(R.color.accent_red))
        binding.quickStopBtn.visibility = View.VISIBLE
        binding.topPctText.text = "REC"
        binding.topFramesText.text = "0s"
        binding.statusDetailText.text = "Recording 1080p raw video (.mp4)..."
        updateActionButtons()

        activeRecording = vc.output
            .prepareRecording(this, outputOpts)
            .start(ContextCompat.getMainExecutor(this)) { event ->
                when (event) {
                    is VideoRecordEvent.Status -> {
                        val secs = event.recordingStats.recordedDurationNanos / 1_000_000_000L
                        binding.topFramesText.text = "${secs}s"
                    }
                    is VideoRecordEvent.Finalize -> {
                        videoRecordingActive.set(false)
                        activeRecording = null
                        if (!event.hasError() && outFile.isFile && outFile.length() > 0L) {
                            val mb = outFile.length().toDouble() / (1024.0 * 1024.0)
                            val mbStr = String.format(Locale.US, "%.1f", mb)
                            binding.statusDetailText.text = "Recorded $mbStr MB MP4 video."
                            enterCompletionView(
                                "Video Recorded ($mbStr MB)",
                                "Save or share the recorded MP4 video to unpack on PC via light-beam unpack.",
                            )
                        } else {
                            binding.statusDetailText.text = "Video recording stopped."
                            updateActionButtons()
                        }
                    }
                }
            }
    }

    private fun stopAllCapture(clearSpool: Boolean) {
        if (videoRecordingActive.get()) {
            activeRecording?.stop()
        }
        val wasStreaming = streamingActive.getAndSet(false)
        if (clearSpool) {
            diskSpooler.clearAll()
        } else if (wasStreaming) {
            val stillDraining = diskSpooler.stopSpoolingAndDrain()
            if (stillDraining && liveAssembledFiles == null) {
                val st = diskSpooler.stats()
                binding.statusDetailText.text =
                    "Camera stopped — draining ${st.queuedFrames + st.activeWorkers} buffered frame(s) from disk..."
            }
        }
        binding.autoToggleBtn.text = getString(R.string.btn_start_capture)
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
        synchronized(snapshots) { snapshots.add(file) }
        binding.root.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
        binding.statusDetailText.text = message
        updateActionButtons()
    }

    private fun updatePipelineStatsText() {
        val st = diskSpooler.stats()
        val started = captureStartedMs.get()
        val elapsedSec = if (started > 0L) maxOf(0.2, (SystemClock.elapsedRealtime() - started) / 1000.0) else 0.0
        val fps = if (elapsedSec > 0.0) analyzedCount.get() / elapsedSec else 0.0
        val mb = st.pendingBytes.toDouble() / (1024.0 * 1024.0)
        val disc = discardedNonQr.get() + discardedDup.get()
        binding.pipelineStatsText.text = String.format(
            Locale.US,
            "Workers: %d | Disk Spool: %d queued (%.1f MB) | Rate: %.1f fps | Discarded: %d",
            st.workerCount,
            st.queuedFrames,
            mb,
            fps,
            disc,
        )
    }

    private fun updateActionButtons() {
        val snapCount = synchronized(snapshots) { snapshots.size }
        binding.snapshotCountPill.text = "$snapCount snap${if (snapCount == 1) "" else "s"}"

        val hasVerified = liveRestoredZipFile?.isFile == true && liveAssembledFiles != null
        binding.drawerRestoredRow.visibility = if (hasVerified) View.VISIBLE else View.GONE
        binding.completionRestoredSection.visibility = if (hasVerified) View.VISIBLE else View.GONE

        val hasVideo = recordedVideoFile?.isFile == true && !videoRecordingActive.get()
        binding.drawerVideoRow.visibility = if (hasVideo) View.VISIBLE else View.GONE
        binding.completionVideoSection.visibility = if (hasVideo) View.VISIBLE else View.GONE

        val hasSnaps = snapCount > 0 && !isAnyCaptureRunning()
        binding.shareZipBtn.isEnabled = hasSnaps
        binding.shareLatestBtn.isEnabled = hasSnaps
        binding.uploadUnpackBtn.isEnabled = hasSnaps
        binding.completionShareZipBtn.isEnabled = snapCount > 0
        binding.completionShareLatestBtn.isEnabled = snapCount > 0
        binding.completionShareAllBtn.isEnabled = snapCount > 0
        binding.completionUploadBtn.isEnabled = snapCount > 0
        binding.refocusBtn.isEnabled = cameraActive
        binding.focusLockBtn.isEnabled = cameraActive

        updatePipelineStatsText()
    }

    // --- Export, Email & Google Drive Sharing Helpers ---

    private fun saveVerifiedZipToDownloads() {
        val zip = liveRestoredZipFile ?: return
        lifecycleScope.launch {
            withContext(Dispatchers.IO) { saveFileToDownloads(zip, zip.name, "application/zip") }
            Toast.makeText(this@MainActivity, "Saved ${zip.name} to Downloads", Toast.LENGTH_LONG).show()
            binding.completionSubtitle.text = "Saved ${zip.name} to Downloads."
        }
    }

    private fun shareVerifiedZip(target: String) {
        val zip = liveRestoredZipFile ?: return
        val uri = FileProvider.getUriForFile(this, "${packageName}.fileprovider", zip)
        val fileCount = liveAssembledFiles?.size ?: 0
        val intent = Intent(Intent.ACTION_SEND).apply {
            type = if (target == "email") "message/rfc822" else "application/zip"
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_SUBJECT, "light-beam Verified Archive ($fileCount file(s))")
            putExtra(Intent.EXTRA_TEXT, "SHA-256 verified optical transfer archive from light-beam.")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            if (target == "drive") {
                setPackage("com.google.android.apps.docs")
            }
        }
        try {
            if (target == "drive") {
                startActivity(intent)
            } else {
                startActivity(Intent.createChooser(intent, "Share verified ZIP"))
            }
        } catch (_: Exception) {
            // Fallback to generic system share sheet if Drive or Email app is not installed
            intent.setPackage(null)
            intent.type = "application/zip"
            startActivity(Intent.createChooser(intent, "Share verified ZIP"))
        }
    }

    private fun saveRecordedVideoToMovies() {
        val vid = recordedVideoFile ?: return
        lifecycleScope.launch {
            withContext(Dispatchers.IO) { saveFileToDownloads(vid, vid.name, "video/mp4") }
            Toast.makeText(this@MainActivity, "Saved ${vid.name} to Downloads", Toast.LENGTH_LONG).show()
            binding.completionSubtitle.text = "Saved ${vid.name} to Downloads."
        }
    }

    private fun shareRecordedVideo() {
        val vid = recordedVideoFile ?: return
        val uri = FileProvider.getUriForFile(this, "${packageName}.fileprovider", vid)
        val shareIntent = Intent(Intent.ACTION_SEND).apply {
            type = "video/mp4"
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_SUBJECT, vid.name)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        startActivity(Intent.createChooser(shareIntent, "Share light-beam MP4 video"))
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

    private fun shareAllFrames() {
        val list = synchronized(snapshots) { snapshots.toList() }
        if (list.isEmpty()) return
        val uris = ArrayList<Uri>(list.size)
        for (f in list) {
            uris.add(FileProvider.getUriForFile(this, "${packageName}.fileprovider", f))
        }
        val intent = Intent(Intent.ACTION_SEND_MULTIPLE).apply {
            type = "image/jpeg"
            putParcelableArrayListExtra(Intent.EXTRA_STREAM, uris)
            putExtra(Intent.EXTRA_SUBJECT, "light-beam Captured Frames (${list.size})")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        startActivity(Intent.createChooser(intent, "Share ${list.size} captured frames"))
    }

    private fun exportAndShareZip() {
        val list = synchronized(snapshots) { snapshots.toList() }
        if (list.isEmpty()) return
        lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Bundling ${list.size} snapshot(s) into ZIP..."
                val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
                val zipName = "light-beam-snapshots-$stamp.zip"
                val cacheZip = File(exportsDir, zipName)

                withContext(Dispatchers.IO) {
                    SnapshotZipExporter.buildZip(list, cacheZip)
                    saveFileToDownloads(cacheZip, zipName, "application/zip")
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

    private fun saveFileToDownloads(srcFile: File, displayName: String, mimeType: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, displayName)
                put(MediaStore.Downloads.MIME_TYPE, mimeType)
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
            if (uri != null) {
                contentResolver.openOutputStream(uri)?.use { out ->
                    srcFile.inputStream().use { input -> input.copyTo(out) }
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
        val list = synchronized(snapshots) { snapshots.toList() }
        if (list.isEmpty()) return

        lifecycleScope.launch {
            try {
                binding.statusDetailText.text = "Uploading ${list.size} snapshot(s)..."
                val tempZip = File(exportsDir, "upload_batch.zip")
                val summary = withContext(Dispatchers.IO) {
                    SnapshotZipExporter.buildZip(list, tempZip)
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
