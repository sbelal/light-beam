package com.lightbeam.capture

import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.DataOutputStream
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

data class BeamFrameInfo(
    val globalIndex: Int,
    val encodedPath: String,
    val frameIndex: Int,
    val totalFileFrames: Int,
    val transferId: String,
)

data class BeamManifest(
    val mode: String,
    val profile: String,
    val sourceFileCount: Int,
    val totalFrames: Int,
    val frames: List<BeamFrameInfo>,
)

data class UnpackSummary(
    val jobId: String,
    val scannedCount: Int,
    val restoredCount: Int,
    val completeTransfers: Int,
    val totalTransfers: Int,
    val downloadZipUrl: String?,
)

/**
 * Lightweight HTTP client coordinating with a `light-beam serve` Sender Server
 * and/or uploading captured snapshot ZIPs to a `light-beam web` Unpacker.
 *
 * Uses JDK [HttpURLConnection] and Android's built-in `org.json` with zero
 * third-party networking dependencies.
 */
class SenderSyncClient(
    private val connectTimeoutMs: Int = 8_000,
    private val readTimeoutMs: Int = 60_000,
) {
    fun fetchManifest(serverUrl: String): BeamManifest {
        val base = normalizeBaseUrl(serverUrl)
        val body = requestJson("GET", "$base/api/manifest", null)
        val root = JSONObject(body)
        val framesJson = root.optJSONArray("frames")
        val frames = mutableListOf<BeamFrameInfo>()
        if (framesJson != null) {
            for (i in 0 until framesJson.length()) {
                val item = framesJson.getJSONObject(i)
                frames.add(
                    BeamFrameInfo(
                        globalIndex = item.getInt("global_index"),
                        encodedPath = item.optString("encoded_path", "frame_$i"),
                        frameIndex = item.optInt("frame_index", 0),
                        totalFileFrames = item.optInt("total_file_frames", 1),
                        transferId = item.optString("transfer_id", ""),
                    )
                )
            }
        }
        return BeamManifest(
            mode = root.optString("mode", "per-file"),
            profile = root.optString("profile", "balanced"),
            sourceFileCount = root.optInt("source_file_count", 1),
            totalFrames = root.getInt("total_frames"),
            frames = frames,
        )
    }

    fun pauseSender(serverUrl: String) {
        val base = normalizeBaseUrl(serverUrl)
        val payload = JSONObject().put("action", "pause").toString()
        requestJson("POST", "$base/api/control", payload)
    }

    fun jumpToFrame(serverUrl: String, index: Int) {
        val base = normalizeBaseUrl(serverUrl)
        val payload = JSONObject()
            .put("action", "jump")
            .put("index", index)
            .toString()
        requestJson("POST", "$base/api/control", payload)
    }

    fun uploadSnapshotZipToUnpacker(serverUrl: String, zipFile: File): UnpackSummary {
        val base = normalizeBaseUrl(serverUrl)
        val boundary = "----LightBeamAndroid${System.currentTimeMillis()}"
        val conn = (URL("$base/api/unpack").openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            doOutput = true
            connectTimeout = connectTimeoutMs
            readTimeout = readTimeoutMs
            setRequestProperty("Content-Type", "multipart/form-data; boundary=$boundary")
        }
        try {
            DataOutputStream(conn.outputStream).use { out ->
                out.writeBytes("--$boundary\r\n")
                out.writeBytes(
                    "Content-Disposition: form-data; name=\"files\"; filename=\"${zipFile.name}\"\r\n"
                )
                out.writeBytes("Content-Type: application/zip\r\n\r\n")
                zipFile.inputStream().use { input ->
                    input.copyTo(out)
                }
                out.writeBytes("\r\n--$boundary--\r\n")
                out.flush()
            }

            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = BufferedInputStream(stream).bufferedReader().use { it.readText() }
            if (code !in 200..299) {
                throw IOException("Unpacker HTTP $code: $text")
            }

            val root = JSONObject(text)
            val transfers = root.optJSONArray("transfers")
            val restored = root.optJSONArray("restored_files")
            var completeCount = 0
            val totalTransfers = transfers?.length() ?: 0
            if (transfers != null) {
                for (i in 0 until transfers.length()) {
                    if (transfers.getJSONObject(i).optBoolean("complete", false)) {
                        completeCount++
                    }
                }
            }
            return UnpackSummary(
                jobId = root.optString("job_id", ""),
                scannedCount = root.optInt("scanned_count", 0),
                restoredCount = restored?.length() ?: 0,
                completeTransfers = completeCount,
                totalTransfers = totalTransfers,
                downloadZipUrl = root.optString("download_zip_url", "").ifEmpty { null },
            )
        } finally {
            conn.disconnect()
        }
    }

    private fun requestJson(method: String, urlStr: String, body: String?): String {
        val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
            requestMethod = method
            connectTimeout = connectTimeoutMs
            readTimeout = readTimeoutMs
            setRequestProperty("Accept", "application/json")
            if (body != null) {
                doOutput = true
                setRequestProperty("Content-Type", "application/json")
            }
        }
        try {
            if (body != null) {
                conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.let { BufferedInputStream(it).bufferedReader().use { r -> r.readText() } } ?: ""
            if (code !in 200..299) {
                throw IOException("HTTP $code from $urlStr: $text")
            }
            return text
        } finally {
            conn.disconnect()
        }
    }

    companion object {
        fun normalizeBaseUrl(raw: String): String {
            val trimmed = raw.trim().trimEnd('/')
            if (trimmed.isEmpty()) {
                throw IllegalArgumentException("Sender server URL must not be empty")
            }
            return if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
                trimmed
            } else {
                "http://$trimmed"
            }
        }
    }
}
