package com.lightbeam.capture

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedInputStream
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import java.nio.file.Files
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

class SenderSyncClientTest {

    @Test
    fun fetchesManifestControlsPlaybackAndUploadsZip() {
        val actions = CopyOnWriteArrayList<String>()
        var uploadedLen = 0
        val serverSocket = ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"))
        val port = serverSocket.localPort

        val running = AtomicBoolean(true)
        val worker = thread(isDaemon = true) {
            while (running.get()) {
                val sock = try {
                    serverSocket.accept()
                } catch (_: Exception) {
                    break
                }
                try {
                    sock.use { s ->
                        val inp = BufferedInputStream(s.getInputStream())
                        val headerBuf = StringBuilder()
                        while (true) {
                            val b = inp.read()
                            if (b == -1) break
                            headerBuf.append(b.toChar())
                            if (headerBuf.endsWith("\r\n\r\n")) break
                        }
                        val headerText = headerBuf.toString()
                        val firstLine = headerText.lineSequence().firstOrNull().orEmpty()
                        val path = firstLine.split(" ").getOrNull(1).orEmpty()
                        val contentLen = headerText.lineSequence()
                            .firstOrNull { it.lowercase().startsWith("content-length:") }
                            ?.substringAfter(":")
                            ?.trim()
                            ?.toIntOrNull() ?: 0

                        val bodyBytes = ByteArray(contentLen)
                        var readTotal = 0
                        while (readTotal < contentLen) {
                            val n = inp.read(bodyBytes, readTotal, contentLen - readTotal)
                            if (n <= 0) break
                            readTotal += n
                        }
                        val bodyStr = String(bodyBytes, Charsets.UTF_8)

                        val respJson = when (path) {
                            "/api/manifest" -> """
                                {
                                  "mode": "per-file",
                                  "profile": "balanced",
                                  "source_file_count": 2,
                                  "total_frames": 2,
                                  "frames": [
                                    {"global_index": 0, "encoded_path": "src/a.py", "frame_index": 0, "total_file_frames": 1, "transfer_id": "AABBCCDD"},
                                    {"global_index": 1, "encoded_path": "src/b.py", "frame_index": 0, "total_file_frames": 1, "transfer_id": "11223344"}
                                  ]
                                }
                            """.trimIndent()
                            "/api/control" -> {
                                actions.add(bodyStr)
                                """{"current_index": 1}"""
                            }
                            "/api/unpack" -> {
                                uploadedLen = bodyBytes.size
                                """
                                {
                                  "job_id": "abc123",
                                  "scanned_count": 2,
                                  "transfers": [{"complete": true}, {"complete": true}],
                                  "restored_files": [{"path": "src/a.py"}, {"path": "src/b.py"}],
                                  "download_zip_url": "/api/unpack/abc123/download.zip"
                                }
                                """.trimIndent()
                            }
                            else -> "{}"
                        }
                        val respBytes = respJson.toByteArray(Charsets.UTF_8)
                        val respHeader = "HTTP/1.1 200 OK\r\n" +
                            "Content-Type: application/json\r\n" +
                            "Content-Length: ${respBytes.size}\r\n" +
                            "Connection: close\r\n\r\n"
                        s.getOutputStream().apply {
                            write(respHeader.toByteArray(Charsets.US_ASCII))
                            write(respBytes)
                            flush()
                        }
                    }
                } catch (_: Exception) {
                }
            }
        }

        val dir = Files.createTempDirectory("lb_sync_test").toFile()
        try {
            val url = "http://127.0.0.1:$port"
            val client = SenderSyncClient()

            val manifest = client.fetchManifest(url)
            assertEquals(2, manifest.totalFrames)
            assertEquals("src/a.py", manifest.frames[0].encodedPath)

            client.pauseSender(url)
            client.jumpToFrame(url, 1)
            assertEquals(2, actions.size)
            assertTrue(actions[0].contains("pause"))
            assertTrue(actions[1].contains("jump"))

            val dummyZip = File(dir, "test.zip").apply { writeBytes("PK\u0005\u0006dummy".toByteArray()) }
            val summary = client.uploadSnapshotZipToUnpacker(url, dummyZip)
            assertEquals(2, summary.restoredCount)
            assertEquals(2, summary.completeTransfers)
            assertTrue(uploadedLen > 10)
        } finally {
            running.set(false)
            serverSocket.close()
            worker.join(2_000)
            dir.deleteRecursively()
        }
    }
}
