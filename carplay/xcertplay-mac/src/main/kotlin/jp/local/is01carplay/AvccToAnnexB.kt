package jp.local.is01carplay

class AvccToAnnexB {
    private var spsList: List<ByteArray> = emptyList()
    private var ppsList: List<ByteArray> = emptyList()
    private var nalLengthSize: Int = 4
    private var parameterSets: ByteArray = ByteArray(0)

    val hasConfig: Boolean
        get() = spsList.isNotEmpty() || ppsList.isNotEmpty()

    fun configure(avcC: ByteArray): ByteArray {
        if (avcC.isEmpty()) return ByteArray(0)
        if (startsWithStartCode(avcC)) return avcC.copyOf()
        require(avcC.size >= 7) { "avcC too short: ${avcC.size}" }
        nalLengthSize = (avcC[4].toInt() and 0x03) + 1
        var pos = 6
        val numSps = avcC[5].toInt() and 0x1F
        val sps = mutableListOf<ByteArray>()
        for (i in 0 until numSps) {
            if (pos + 2 > avcC.size) break
            val len = ((avcC[pos].toInt() and 0xFF) shl 8) or (avcC[pos + 1].toInt() and 0xFF)
            pos += 2
            if (len < 0 || pos + len > avcC.size) break
            sps.add(avcC.copyOfRange(pos, pos + len))
            pos += len
        }
        val pps = mutableListOf<ByteArray>()
        if (pos < avcC.size) {
            val numPps = avcC[pos].toInt() and 0xFF
            pos++
            for (i in 0 until numPps) {
                if (pos + 2 > avcC.size) break
                val len = ((avcC[pos].toInt() and 0xFF) shl 8) or (avcC[pos + 1].toInt() and 0xFF)
                pos += 2
                if (len < 0 || pos + len > avcC.size) break
                pps.add(avcC.copyOfRange(pos, pos + len))
                pos += len
            }
        }
        spsList = sps
        ppsList = pps
        parameterSets = buildAnnexB(sps) + buildAnnexB(pps)
        return parameterSets.copyOf()
    }

    fun convertFrame(avccFrame: ByteArray): ByteArray {
        if (avccFrame.isEmpty()) return ByteArray(0)
        if (startsWithStartCode(avccFrame)) return avccFrame
        // First pass: parse NAL units, guarding malformed input.
        val nals = mutableListOf<ByteArray>()
        var pos = 0
        while (pos + nalLengthSize <= avccFrame.size) {
            var length = 0L
            for (i in 0 until nalLengthSize) {
                length = (length shl 8) or (avccFrame[pos + i].toInt() and 0xFF).toLong()
            }
            pos += nalLengthSize
            if (length < 0 || length > Int.MAX_VALUE || pos + length > avccFrame.size) break
            if (length == 0L) continue
            nals.add(avccFrame.copyOfRange(pos, pos + length.toInt()))
            pos += length.toInt()
        }
        val hasIdr = nals.any { it.isNotEmpty() && (it[0].toInt() and 0x1F) == 5 }
        val out = ArrayList<Byte>()
        if (hasIdr) out.addAll(parameterSets.toList())
        for (nal in nals) {
            out.addAll(START_CODE.toList())
            out.addAll(nal.toList())
        }
        return ByteArray(out.size) { out[it] }
    }

    private fun buildAnnexB(nals: List<ByteArray>): ByteArray {
        val out = ArrayList<Byte>()
        for (nal in nals) {
            out.addAll(START_CODE.toList())
            out.addAll(nal.toList())
        }
        return ByteArray(out.size) { out[it] }
    }

    companion object {
        private val START_CODE = byteArrayOf(0, 0, 0, 1)

        fun startsWithStartCode(data: ByteArray): Boolean {
            if (data.size >= 4 && data[0] == 0.toByte() && data[1] == 0.toByte() && data[2] == 0.toByte() && data[3] == 1.toByte()) return true
            if (data.size >= 3 && data[0] == 0.toByte() && data[1] == 0.toByte() && data[2] == 1.toByte()) return true
            return false
        }
    }
}
