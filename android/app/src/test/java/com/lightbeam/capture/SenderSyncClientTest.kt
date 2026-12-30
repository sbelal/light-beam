package com.lightbeam.capture

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedInputStream
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import java.nio.file.Files
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

class SenderSyncClientTest {

    @Test
    fun uploadsSnapshotZipToUnpacker() {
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

                        val respJson = if (path == "/api/unpack") {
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
                        } else {
                            "{}"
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

        val dir = Files.createTempDirectory("lb_unpack_upload_test").toFile()
        try {
            val url = "http://127.0.0.1:$port"
            val client = SenderSyncClient()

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
