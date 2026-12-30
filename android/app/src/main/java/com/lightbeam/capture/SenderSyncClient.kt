package com.lightbeam.capture

import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.DataOutputStream
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

data class UnpackSummary(
    val jobId: String,
    val scannedCount: Int,
    val restoredCount: Int,
    val completeTransfers: Int,
    val totalTransfers: Int,
    val downloadZipUrl: String?,
)

/**
 * Lightweight HTTP client for uploading captured snapshot ZIPs to a
 * `light-beam serve` Unpacker endpoint (`/api/unpack`).
 *
 * Uses JDK [HttpURLConnection] and Android's built-in `org.json` with zero
 * third-party networking dependencies.
 */
class SenderSyncClient(
    private val connectTimeoutMs: Int = 8_000,
    private val readTimeoutMs: Int = 60_000,
) {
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

    private fun normalizeBaseUrl(raw: String): String {
        val trimmed = raw.trim().trimEnd('/')
        return if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
            trimmed
        } else {
            "https://$trimmed"
        }
    }
}
