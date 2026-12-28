package com.lightbeam.capture

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.zip.ZipFile

class SnapshotZipExporterTest {

    @Test
    fun exportsSnapshotsAsValidStoreModeZip() {
        val dir = Files.createTempDirectory("lb_zip_test").toFile()
        try {
            val f1 = File(dir, "beam_0001.jpg").apply { writeBytes(byteArrayOf(1, 2, 3, 4, 5)) }
            val f2 = File(dir, "beam_0002.jpg").apply { writeBytes("fake-jpeg-data".toByteArray()) }
            val outZip = File(dir, "snapshots.zip")

            SnapshotZipExporter.buildZip(listOf(f1, f2), outZip)

            ZipFile(outZip).use { zf ->
                assertEquals(2, zf.size())
                val b1 = zf.getInputStream(zf.getEntry("beam_0001.jpg")).readBytes()
                val b2 = zf.getInputStream(zf.getEntry("beam_0002.jpg")).readBytes()
                assertArrayEquals(byteArrayOf(1, 2, 3, 4, 5), b1)
                assertArrayEquals("fake-jpeg-data".toByteArray(), b2)
            }
        } finally {
            dir.deleteRecursively()
        }
    }
}
