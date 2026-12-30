package jp.local.is01carplay

import com.shilapi.xcertplay.airplay.AudioCodecKind
import com.shilapi.xcertplay.airplay.AudioFormat
import com.shilapi.xcertplay.airplay.AudioStreamId
import java.io.Closeable
import java.io.OutputStream
import java.net.Socket
import java.util.concurrent.ConcurrentHashMap
import javax.sound.sampled.AudioSystem
import javax.sound.sampled.SourceDataLine

class CarPlayAudioPlayer(
    initialMode: String = "mac",
    private val audioTcpTarget: String? = null,
    private val log: (String) -> Unit = {}
) : Closeable {

    @Volatile
    private var mode: String = normalizeMode(initialMode)

    private val players = ConcurrentHashMap<AudioStreamId, StreamPlayer>()
    private val tcpLock = Any()
    private var tcpSocket: Socket? = null
    private var tcpOut: OutputStream? = null

    private fun normalizeMode(raw: String): String {
        val m = raw.trim().lowercase()
        return if (m == "is01" || m == "off") m else "mac"
    }

    fun getMode(): String = mode

    fun setMode(newMode: String) {
        val next = normalizeMode(newMode)
        val prev = mode
        mode = next
        if (prev != next) {
            log("CarPlayAudioPlayer: mode $prev -> $next")
            if (next != "is01") {
                closeTcp()
            }
            if (next == "mac") {
                reopenLpcmLines()
            }
        }
    }

    private fun reopenLpcmLines() {
        for ((id, player) in players) {
            if (player.codec != AudioCodecKind.LPCM) continue
            synchronized(player.writeLock) {
                runCatching {
                    player.line?.let { l ->
                        runCatching { l.stop() }
                        runCatching { l.close() }
                    }
                    player.line = null
                    val audioFormat = javax.sound.sampled.AudioFormat(
                        player.sampleRate.toFloat(), 16, player.channels, true, false
                    )
                    val bufferSize = (player.sampleRate * player.channels * 2 * 0.2).toInt().coerceAtLeast(4096)
                    val line = AudioSystem.getSourceDataLine(audioFormat)
                    line.open(audioFormat, bufferSize)
                    line.start()
                    player.line = line
                    log("CarPlayAudioPlayer: reopened LPCM line for $id ${player.sampleRate}Hz ${player.channels}ch")
                }.onFailure { e ->
                    log("CarPlayAudioPlayer: failed to reopen LPCM line for $id: ${e.message}")
                }
            }
        }
    }

    private fun byteSwapS16(src: ByteArray): ByteArray {
        val evenLen = src.size and 1.inv()
        val out = ByteArray(evenLen)
        var i = 0
        while (i < evenLen) {
            out[i] = src[i + 1]
            out[i + 1] = src[i]
            i += 2
        }
        return out
    }

    private fun closeTcp() {
        synchronized(tcpLock) {
            runCatching { tcpOut?.close() }
            runCatching { tcpSocket?.close() }
            tcpOut = null
            tcpSocket = null
        }
    }

    private fun sendTcp24kMono(pcm: ByteArray, length: Int, srcRate: Int, srcCh: Int) {
        val target = audioTcpTarget ?: return
        if (length < 2) return
        val outBytes = convertTo24kMonoS16le(pcm, length, srcRate, srcCh)
        if (outBytes.isEmpty()) return
        synchronized(tcpLock) {
            try {
                if (tcpOut == null) {
                    val parts = target.removePrefix("tcp://").split(":", limit = 2)
                    val host = parts.getOrElse(0) { "127.0.0.1" }
                    val port = parts.getOrElse(1) { "18713" }.toIntOrNull() ?: 18713
                    val s = Socket(host, port)
                    s.tcpNoDelay = true
                    tcpSocket = s
                    tcpOut = s.getOutputStream()
                    log("CarPlayAudioPlayer: audio TCP connected to $host:$port")
                }
                tcpOut?.write(outBytes)
                tcpOut?.flush()
            } catch (e: Exception) {
                log("CarPlayAudioPlayer: audio TCP error: ${e.message}")
                runCatching { tcpOut?.close() }
                runCatching { tcpSocket?.close() }
                tcpOut = null
                tcpSocket = null
            }
        }
    }

    private fun shouldForwardToIs01(id: AudioStreamId): Boolean {
        if (id.audioType.equals("media", ignoreCase = true)) return true
        // Avoid mixing idle speechRecognition silence on top of active media audio.
        val hasMedia = players.keys.any { it.audioType.equals("media", ignoreCase = true) }
        return !(hasMedia && id.audioType.equals("speechrecognition", ignoreCase = true))
    }

    private fun convertTo24kMonoS16le(src: ByteArray, len: Int, srcRate: Int, srcCh: Int): ByteArray {
        val ch = if (srcCh >= 2) 2 else 1
        val bytesPerFrame = 2 * ch
        val totalFrames = len / bytesPerFrame
        if (totalFrames <= 0) return ByteArray(0)
        val step = if (srcRate == 48000) 2 else 1
        val outFrames = totalFrames / step
        if (outFrames <= 0) return ByteArray(0)
        val out = ByteArray(outFrames * 2)
        var oi = 0
        var f = 0
        while (f + step <= totalFrames && oi + 1 < out.size) {
            var acc = 0
            var count = 0
            for (k in 0 until step) {
                val base = (f + k) * bytesPerFrame
                val s0 = ((src[base + 1].toInt() shl 8) or (src[base].toInt() and 0xFF)).toShort().toInt()
                if (ch == 2) {
                    val s1 = ((src[base + 3].toInt() shl 8) or (src[base + 2].toInt() and 0xFF)).toShort().toInt()
                    acc += (s0 + s1) / 2
                } else {
                    acc += s0
                }
                count++
            }
            val sample = (acc / count).coerceIn(-32768, 32767)
            out[oi] = (sample and 0xFF).toByte()
            out[oi + 1] = ((sample ushr 8) and 0xFF).toByte()
            oi += 2
            f += step
        }
        return if (oi == out.size) out else out.copyOf(oi)
    }

    private class StreamPlayer(
        val codec: AudioCodecKind,
        val sampleRate: Int,
        val channels: Int,
        var line: SourceDataLine? = null,
        var process: Process? = null,
        var pumpThread: Thread? = null,
        var opusLogged: Boolean = false
    ) {
        val writeLock = Any()
    }

    fun onAudioStarted(id: AudioStreamId, format: AudioFormat) {
        players.remove(id)?.close()
        val player = StreamPlayer(
            codec = format.codec,
            sampleRate = format.sampleRate,
            channels = format.channels
        )
        when (format.codec) {
            AudioCodecKind.LPCM -> {
                runCatching {
                    val audioFormat = javax.sound.sampled.AudioFormat(
                        format.sampleRate.toFloat(), 16, format.channels, true, false
                    )
                    val bufferSize = (format.sampleRate * format.channels * 2 * 0.2).toInt().coerceAtLeast(4096)
                    val line = AudioSystem.getSourceDataLine(audioFormat)
                    line.open(audioFormat, bufferSize)
                    line.start()
                    player.line = line
                    log("CarPlayAudioPlayer: LPCM started for $id ${format.sampleRate}Hz ${format.channels}ch (mode=$mode)")
                }.onFailure { e ->
                    log("CarPlayAudioPlayer: failed to open LPCM line for $id: ${e.message}")
                }
            }
            AudioCodecKind.AAC_LC -> {
                runCatching {
                    val audioFormat = javax.sound.sampled.AudioFormat(
                        48000f, 16, 2, true, false
                    )
                    val bufferSize = (48000 * 2 * 2 * 0.2).toInt().coerceAtLeast(4096)
                    val line = AudioSystem.getSourceDataLine(audioFormat)
                    line.open(audioFormat, bufferSize)
                    line.start()
                    player.line = line

                    val pb = ProcessBuilder(
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-fflags", "nobuffer", "-flags", "low_delay",
                        "-f", "aac", "-i", "pipe:0",
                        "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"
                    )
                    pb.redirectError(ProcessBuilder.Redirect.DISCARD)
                    val process = pb.start()
                    player.process = process

                    val pump = Thread({
                        try {
                            val input = process.inputStream
                            val output = line
                            val buf = ByteArray(8192)
                            var n: Int
                            while (!Thread.currentThread().isInterrupted) {
                                n = input.read(buf)
                                if (n < 0) break
                                if (n > 0) {
                                    val m = mode
                                    if (m == "mac") {
                                        synchronized(player.writeLock) {
                                            if (output.isRunning) {
                                                output.write(buf, 0, n)
                                            }
                                        }
                                    } else if (m == "is01" && shouldForwardToIs01(id)) {
                                        sendTcp24kMono(buf, n, 48000, 2)
                                    }
                                }
                            }
                        } catch (e: Exception) {
                            log("CarPlayAudioPlayer: ffmpeg pump stopped for $id: ${e.message}")
                        }
                    }, "CarPlayAudioPlayer-ffmpeg-pump")
                    pump.isDaemon = true
                    player.pumpThread = pump
                    pump.start()
                    log("CarPlayAudioPlayer: AAC_LC started for $id via ffmpeg ${format.sampleRate}Hz ${format.channels}ch (mode=$mode)")
                }.onFailure { e ->
                    log("CarPlayAudioPlayer: failed to open AAC_LC pipeline for $id: ${e.message}")
                    player.line?.let { runCatching { it.stop(); it.close() } }
                    player.process?.let { runCatching { it.destroyForcibly() } }
                    player.line = null
                    player.process = null
                }
            }
            AudioCodecKind.OPUS -> {
                if (!player.opusLogged) {
                    player.opusLogged = true
                    log("CarPlayAudioPlayer: OPUS playback is not enabled on this stream ($id), ignoring payloads")
                }
            }
        }
        players[id] = player
    }

    fun onAudioRtp(id: AudioStreamId, format: AudioFormat, rtp: ByteArray) {
        if (rtp.size <= 12) return
        val csrcCount = rtp[0].toInt() and 0x0F
        val offset = 12 + csrcCount * 4
        if (offset >= rtp.size) return
        val payload = rtp.copyOfRange(offset, rtp.size)
        if (payload.isEmpty()) return

        var player = players[id]
        if (player == null) {
            onAudioStarted(id, format)
            player = players[id] ?: return
        }

        val m = mode
        if (m == "off") return

        when (player.codec) {
            AudioCodecKind.LPCM -> {
                // AirPlay CarPlay LPCM arrives in signed 16-bit Big-Endian (matches DiPlay AndroidMediaSink).
                val pcmLe = byteSwapS16(payload)
                if (m == "mac") {
                    val line = player.line ?: return
                    synchronized(player.writeLock) {
                        runCatching {
                            if (line.isRunning) line.write(pcmLe, 0, pcmLe.size)
                        }
                    }
                } else if (m == "is01" && shouldForwardToIs01(id)) {
                    sendTcp24kMono(pcmLe, pcmLe.size, format.sampleRate, format.channels)
                }
            }
            AudioCodecKind.AAC_LC -> {
                val process = player.process ?: return
                val header = buildAdtsHeader(payload.size, format.sampleRate, format.channels)
                synchronized(player.writeLock) {
                    runCatching {
                        if (process.isAlive) {
                            val out = process.outputStream
                            out.write(header)
                            out.write(payload)
                            out.flush()
                        }
                    }
                }
            }
            AudioCodecKind.OPUS -> {
                // Logged once in onAudioStarted; ignore payloads safely.
            }
        }
    }

    fun onAudioStopped(id: AudioStreamId) {
        players.remove(id)?.close()
    }

    override fun close() {
        val all = players.values.toList()
        players.clear()
        all.forEach { it.close() }
        closeTcp()
    }

    private fun StreamPlayer.close() {
        runCatching {
            pumpThread?.interrupt()
        }
        runCatching {
            process?.let { p ->
                runCatching { p.outputStream.close() }
                if (p.isAlive) p.destroy()
                runCatching {
                    if (!p.waitFor(500, java.util.concurrent.TimeUnit.MILLISECONDS)) {
                        p.destroyForcibly()
                    }
                }
            }
        }
        runCatching {
            line?.let { l ->
                runCatching { l.drain() }
                runCatching { l.stop() }
                runCatching { l.close() }
            }
        }
        line = null
        process = null
        pumpThread = null
    }

    fun buildAdtsHeader(framePayloadLength: Int, sampleRate: Int, channels: Int): ByteArray {
        val profileIdx = 1 // AAC-LC
        val freqIdx = when (sampleRate) {
            96000 -> 0
            88200 -> 1
            64000 -> 2
            48000 -> 3
            44100 -> 4
            32000 -> 5
            24000 -> 6
            22050 -> 7
            16000 -> 8
            12000 -> 9
            11025 -> 10
            8000 -> 11
            7350 -> 12
            else -> 3
        }
        val channelCfg = channels.coerceIn(1, 2)
        val frameLength = 7 + framePayloadLength
        val bufferFullness = 0x07FF
        val header = ByteArray(7)
        header[0] = 0xFF.toByte()
        header[1] = (0xF0 or (profileIdx shl 6) or (freqIdx shr 1)).toByte()
        header[2] = (((freqIdx and 0x01) shl 7) or (channelCfg shl 3) or ((frameLength shr 11) and 0x03)).toByte()
        header[3] = ((frameLength shr 3) and 0xFF).toByte()
        header[4] = (((frameLength and 0x07) shl 5) or ((bufferFullness shr 6) and 0x03)).toByte()
        header[5] = (((bufferFullness and 0x3F) shl 2) or 0x03).toByte()
        header[6] = 0xFF.toByte()
        return header
    }
}
