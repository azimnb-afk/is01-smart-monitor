package jp.local.is01carplay

import org.junit.Assert.*
import org.junit.Test

class AvccToAnnexBTest {
    private val sps = byteArrayOf(0x67, 0x42, 0x00, 0x1e, 0x01, 0x02, 0x03)
    private val pps = byteArrayOf(0x68, 0x42, 0x00, 0x10, 0x04, 0x05)

    private fun makeAvcC(sps: ByteArray, pps: ByteArray): ByteArray {
        val out = java.io.ByteArrayOutputStream()
        out.write(1) // version
        out.write(0x42); out.write(0x00); out.write(0x1e) // profile/compat/level
        out.write(0xFF) // nalLengthSize=4 (11)
        out.write(0xE1) // numSps=1
        out.write((sps.size ushr 8) and 0xFF); out.write(sps.size and 0xFF); out.write(sps)
        out.write(1) // numPps
        out.write((pps.size ushr 8) and 0xFF); out.write(pps.size and 0xFF); out.write(pps)
        return out.toByteArray()
    }

    private fun lengthPrefixed(nal: ByteArray): ByteArray {
        val out = java.io.ByteArrayOutputStream()
        out.write((nal.size ushr 24) and 0xFF); out.write((nal.size ushr 16) and 0xFF)
        out.write((nal.size ushr 8) and 0xFF); out.write(nal.size and 0xFF)
        out.write(nal)
        return out.toByteArray()
    }

    private fun annexB(nals: List<ByteArray>): ByteArray {
        val out = java.io.ByteArrayOutputStream()
        for (n in nals) { out.write(byteArrayOf(0, 0, 0, 1)); out.write(n) }
        return out.toByteArray()
    }

    @Test fun configureReturnsSpsPpsAnnexB() {
        val conv = AvccToAnnexB()
        val result = conv.configure(makeAvcC(sps, pps))
        assertArrayEquals(annexB(listOf(sps, pps)), result)
        assertTrue(conv.hasConfig)
    }

    @Test fun idrFramePrependsParameterSets() {
        val conv = AvccToAnnexB(); conv.configure(makeAvcC(sps, pps))
        val idr = byteArrayOf(0x65, 0x88.toByte(), 0x84.toByte())
        val result = conv.convertFrame(lengthPrefixed(idr))
        assertArrayEquals(annexB(listOf(sps, pps, idr)), result)
    }

    @Test fun nonIdrFrameDoesNotPrepend() {
        val conv = AvccToAnnexB(); conv.configure(makeAvcC(sps, pps))
        val nal = byteArrayOf(0x41, 0x9a.toByte(), 0x01)
        assertArrayEquals(annexB(listOf(nal)), conv.convertFrame(lengthPrefixed(nal)))
    }

    @Test fun multipleNalsConverted() {
        val conv = AvccToAnnexB(); conv.configure(makeAvcC(sps, pps))
        val a = byteArrayOf(0x41, 0x01); val b = byteArrayOf(0x41, 0x02)
        val frame = lengthPrefixed(a) + lengthPrefixed(b)
        assertArrayEquals(annexB(listOf(a, b)), conv.convertFrame(frame))
    }

    @Test fun emptyAndTruncatedSafety() {
        val conv = AvccToAnnexB()
        assertArrayEquals(ByteArray(0), conv.convertFrame(ByteArray(0)))
        assertArrayEquals(ByteArray(0), conv.convertFrame(byteArrayOf(0, 0)))
        // Declared length beyond available bytes -> no NALs emitted.
        assertArrayEquals(ByteArray(0), conv.convertFrame(byteArrayOf(0, 0, 0, 10, 0x41)))
        val already = annexB(listOf(byteArrayOf(0x41, 0x01)))
        assertArrayEquals(already, conv.convertFrame(already))
    }
}
