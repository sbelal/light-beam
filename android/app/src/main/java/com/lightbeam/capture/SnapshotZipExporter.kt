package com.lightbeam.capture

import java.io.BufferedOutputStream
import java.io.File
import java.io.FileOutputStream
import java.util.zip.CRC32
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/**
 * Packages captured JPEG snapshots into a portable Store-mode `.zip` archive
 * ready to be transferred to another machine and unpacked via `light-beam unzip`.
 *
 * Uses `ZipEntry.STORED` since camera JPEGs are already compressed, avoiding
 * wasted CPU and battery on mobile devices.
 */
object SnapshotZipExporter {
    fun buildZip(snapshots: List<File>, outputZip: File): File {
        require(snapshots.isNotEmpty()) { "No snapshots to export" }
        outputZip.parentFile?.mkdirs()

        ZipOutputStream(BufferedOutputStream(FileOutputStream(outputZip))).use { zos ->
            val usedNames = HashSet<String>()
            for ((idx, file) in snapshots.withIndex()) {
                if (!file.isFile) continue
                val bytes = file.readBytes()
                val crc = CRC32().apply { update(bytes) }.value

                var entryName = file.name
                if (!usedNames.add(entryName)) {
                    entryName = "snap_${String.format("%04d", idx + 1)}_${file.name}"
                    usedNames.add(entryName)
                }

                val entry = ZipEntry(entryName).apply {
                    method = ZipEntry.STORED
                    size = bytes.size.toLong()
                    compressedSize = bytes.size.toLong()
                    this.crc = crc
                }
                zos.putNextEntry(entry)
                zos.write(bytes)
                zos.closeEntry()
            }
        }
        return outputZip
    }
}
