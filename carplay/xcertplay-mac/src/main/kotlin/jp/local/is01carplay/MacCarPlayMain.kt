package jp.local.is01carplay

import com.shilapi.xcertplay.airplay.AirPlayConfig
import com.shilapi.xcertplay.airplay.AirPlayContact
import com.shilapi.xcertplay.airplay.AirPlayDeviceInfo
import com.shilapi.xcertplay.airplay.AirPlayDisplayConfig
import com.shilapi.xcertplay.airplay.AirPlayIdentity
import com.shilapi.xcertplay.airplay.AirPlayMediaHandler
import com.shilapi.xcertplay.airplay.AirPlaySession
import com.shilapi.xcertplay.airplay.AirPlaySessionListener
import com.shilapi.xcertplay.airplay.AirPlayTcpAccepted
import com.shilapi.xcertplay.airplay.AudioFormat
import com.shilapi.xcertplay.airplay.AudioStreamId
import com.shilapi.xcertplay.airplay.CarPlayMediaEngine
import com.shilapi.xcertplay.airplay.MediaSink
import com.shilapi.xcertplay.airplay.PairingStore
import com.shilapi.xcertplay.airplay.VideoCodec
import com.shilapi.xcertplay.transport.Iap2ArtworkTransfer
import com.shilapi.xcertplay.iap2.session.Iap2Session
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import com.shilapi.xcertplay.mfi.Iap2MfiAuthenticationClient
import com.shilapi.xcertplay.mfi.LocalMfiAuthenticationClient
import com.shilapi.xcertplay.mfi.MfiAuthenticator
import com.shilapi.xcertplay.transport.BlockingDuplexByteStream
import com.shilapi.xcertplay.transport.Iap2IdentificationConfig
import com.shilapi.xcertplay.transport.Iap2WiredCarPlayEndpoint
import com.shilapi.xcertplay.transport.Iap2WiredControlClient
import java.io.BufferedReader
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.io.PrintWriter
import java.net.Inet6Address
import java.net.InetAddress
import java.net.NetworkInterface
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketException
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Base64
import java.util.Date
import java.util.Properties
import java.util.concurrent.CountDownLatch
import java.util.concurrent.atomic.AtomicLong
import kotlin.concurrent.thread
import kotlin.system.exitProcess

private val timestampFormat = SimpleDateFormat("yyyy-MM-dd HH:mm:ss.SSS")

fun log(message: String) {
    System.out.println("[${timestampFormat.format(Date())}] $message")
    System.out.flush()
}

private interface VideoOutput {
    fun write(data: ByteArray)
    fun flush()
    fun close()
}

private class FileVideoOutput(private val stream: FileOutputStream) : VideoOutput {
    override fun write(data: ByteArray) {
        if (data.isNotEmpty()) stream.write(data)
    }
    override fun flush() = stream.flush()
    override fun close() {
        try { stream.flush() } catch (_: Exception) {}
        try { stream.close() } catch (_: Exception) {}
    }
}

private class TcpVideoOutput(private val socket: Socket) : VideoOutput {
    private val stream: OutputStream = socket.getOutputStream()
    override fun write(data: ByteArray) {
        if (data.isNotEmpty()) stream.write(data)
    }
    override fun flush() = stream.flush()
    override fun close() {
        try { stream.flush() } catch (_: Exception) {}
        try { stream.close() } catch (_: Exception) {}
        try { socket.close() } catch (_: Exception) {}
    }
}

fun main(args: Array<String>) {
    fun argValue(name: String, default: String? = null): String? {
        val idx = args.indexOf(name)
        if (idx >= 0 && idx + 1 < args.size) return args[idx + 1]
        return default
    }
    fun intArg(name: String, default: Int): Int {
        return argValue(name, default.toString())?.toIntOrNull() ?: default
    }

    val carkitPort = intArg("--carkit-port", 18710)
    val iface = argValue("--iface", "en11") ?: "en11"
    val ipv6OverrideRaw = argValue("--ipv6")
    val airplayPort = intArg("--airplay-port", 7000)
    val width = intArg("--width", 960)
    val height = intArg("--height", 480)
    val fps = intArg("--fps", 30)
    val mfiDir = argValue("--mfi-dir", "../.vendor/offline-mfi") ?: "../.vendor/offline-mfi"
    val stateDir = argValue("--state-dir", "../.vendor") ?: "../.vendor"
    val videoOut = argValue("--video-out", "../test_carplay.h264") ?: "../test_carplay.h264"
    val touchPort = intArg("--touch-port", 18711)
    val usbInterface = intArg("--usb-interface", 3)
    val currentMa = intArg("--current-ma", 500)
    val audioOutMode = (argValue("--audio-out", "mac") ?: "mac").lowercase()
    val audioTcpTarget = argValue("--audio-tcp")
    val maxSeconds = intArg("--max-seconds", 0)

    val stateDirFile = File(stateDir)
    stateDirFile.mkdirs()

    // --- Identity persistence ---
    val identityFile = File(stateDirFile, "airplay_identity.properties")
    fun loadIdentity(): AirPlayIdentity? {
        return try {
            if (!identityFile.isFile) return null
            val props = Properties()
            FileInputStream(identityFile).use { props.load(it) }
            val priv = props.getProperty("privateKey")?.let { Base64.getDecoder().decode(it) } ?: return null
            val pub = props.getProperty("publicKey")?.let { Base64.getDecoder().decode(it) } ?: return null
            val pairingId = props.getProperty("pairingId") ?: return null
            AirPlayIdentity(priv, pub, pairingId)
        } catch (e: Exception) {
            log("Failed to load AirPlay identity: ${e.message}")
            null
        }
    }
    fun saveIdentity(identity: AirPlayIdentity) {
        try {
            val props = Properties()
            props.setProperty("privateKey", Base64.getEncoder().encodeToString(identity.privateKey))
            props.setProperty("publicKey", Base64.getEncoder().encodeToString(identity.publicKey))
            props.setProperty("pairingId", identity.pairingId)
            FileOutputStream(identityFile).use { props.store(it, "AirPlayIdentity") }
            log("Saved AirPlay identity to ${identityFile.path}")
        } catch (e: Exception) {
            log("Failed to save AirPlay identity: ${e.message}")
        }
    }
    val identity = loadIdentity() ?: AirPlayIdentity.generate().also { saveIdentity(it) }
    log("AirPlay identity ready (publicKey=${identity.publicKeyHex})")

    // Deterministic deviceId from public key: AA:BB:CC:DD:EE:FF
    val digest = MessageDigest.getInstance("SHA-256").digest(identity.publicKey)
    val deviceId = (0 until 6).joinToString(":") { String.format("%02X", digest[it].toInt() and 0xFF) }

    // --- PairingStore persistence ---
    val pairingsFile = File(stateDirFile, "pairings.properties")
    fun persistPairing(identifier: String, key: ByteArray) {
        try {
            val props = Properties()
            if (pairingsFile.isFile) {
                try { FileInputStream(pairingsFile).use { props.load(it) } } catch (_: Exception) {}
            }
            props.setProperty(identifier, Base64.getEncoder().encodeToString(key))
            FileOutputStream(pairingsFile).use { props.store(it, "Pairings") }
        } catch (e: Exception) {
            log("Failed to persist pairing for $identifier: ${e.message}")
        }
    }
    val pairings = PairingStore(onSave = { identifier, key -> persistPairing(identifier, key) })
    try {
        if (pairingsFile.isFile) {
            val props = Properties()
            FileInputStream(pairingsFile).use { props.load(it) }
            for (name in props.stringPropertyNames()) {
                try {
                    val value = props.getProperty(name) ?: continue
                    pairings.save(name, Base64.getDecoder().decode(value))
                } catch (e: Exception) {
                    log("Failed to restore pairing $name: ${e.message}")
                }
            }
        }
    } catch (e: Exception) {
        log("Failed to load pairings: ${e.message}")
    }

    // --- Resolve IPv6 literal & NCM MAC ---
    fun stripScope(addr: String): String = addr.substringBefore('%')
    fun compressLinkLocal(addr: String): String =
        if (addr.startsWith("fe80:0:0:0:", ignoreCase = true)) "fe80::" + addr.substring("fe80:0:0:0:".length) else addr
    var ncmHostMac: String = deviceId
    val ipv6Literal: String = if (!ipv6OverrideRaw.isNullOrBlank()) {
        try {
            val ni = NetworkInterface.getByName(iface)
            val hw = ni?.hardwareAddress
            if (hw != null && hw.size == 6) {
                val m = hw.joinToString(":") { String.format("%02X", it.toInt() and 0xFF) }
                if (m != "02:00:00:00:00:00") ncmHostMac = m
            }
        } catch (_: Exception) {}
        compressLinkLocal(stripScope(ipv6OverrideRaw.trim()))
    } else {
        var found: String? = null
        try {
            val ni = NetworkInterface.getByName(iface)
            if (ni != null) {
                val hw = ni.hardwareAddress
                if (hw != null && hw.size == 6) {
                    val m = hw.joinToString(":") { String.format("%02X", it.toInt() and 0xFF) }
                    if (m != "02:00:00:00:00:00") ncmHostMac = m
                }
                val addrs = ni.inetAddresses
                while (addrs.hasMoreElements()) {
                    val a = addrs.nextElement()
                    if (a is Inet6Address && a.isLinkLocalAddress) {
                        found = compressLinkLocal(stripScope(a.hostAddress))
                        break
                    }
                }
            }
        } catch (e: Exception) {
            log("Interface lookup failed for $iface: ${e.message}")
        }
        found ?: run {
            log("WARNING: no link-local IPv6 found on $iface, falling back to fe80::1")
            "fe80::1"
        }
    }
    log("Chosen IPv6 address: $ipv6Literal (iface=$iface mac=$ncmHostMac)")
    log("DeviceId: $deviceId")

    // --- Video output ---
    val videoLock = Any()
    val videoOutput: VideoOutput = if (videoOut.startsWith("tcp://")) {
        val rest = videoOut.removePrefix("tcp://")
        val hostPort = rest.split(":", limit = 2)
        val host = hostPort.getOrElse(0) { "127.0.0.1" }
        val port = hostPort.getOrElse(1) { "18710" }.toIntOrNull() ?: 18710
        try {
            val sock = Socket(host, port)
            log("Video output TCP connected to $host:$port")
            TcpVideoOutput(sock)
        } catch (e: Exception) {
            log("Video output TCP connect failed $host:$port: ${e.message} (frames will be dropped)")
            TcpVideoOutput(Socket()) // placeholder will fail on write; guarded below
        }
    } else {
        val f = File(videoOut)
        f.parentFile?.mkdirs()
        try {
            FileOutputStream(f).also { log("Video output file: ${f.path}") }.let { FileVideoOutput(it) }
        } catch (e: Exception) {
            log("Video output open failed: ${e.message}")
            FileVideoOutput(FileOutputStream(File.createTempFile("carplay-fallback-", ".h264")))
        }
    }

    val videoFrames = AtomicLong(0)
    val videoBytes = AtomicLong(0)
    val audioPackets = AtomicLong(0)

    val converter = AvccToAnnexB()
    val audioPlayer = CarPlayAudioPlayer(initialMode = audioOutMode, audioTcpTarget = audioTcpTarget, log = ::log)

    val mediaSink = object : MediaSink {
        override fun onVideoCodec(type: Int, codec: VideoCodec) {
            log("Video codec type=$type codec=$codec")
        }
        override fun onVideoConfig(type: Int, codecData: ByteArray) {
            if (type != 110) return
            val out = converter.configure(codecData)
            if (out.isNotEmpty()) {
                synchronized(videoLock) {
                    try { videoOutput.write(out); videoOutput.flush() } catch (e: Exception) { log("Video config write failed: ${e.message}") }
                    videoBytes.addAndGet(out.size.toLong())
                }
            }
            log("Video config type=$type input=${codecData.size} bytes output=${out.size} bytes")
        }
        override fun onVideoFrame(type: Int, naluBytes: ByteArray) {
            if (type != 110) return
            val converted = try { converter.convertFrame(naluBytes) } catch (e: Exception) { log("Video convert failed: ${e.message}"); return }
            if (converted.isNotEmpty()) {
                synchronized(videoLock) {
                    try { videoOutput.write(converted); videoOutput.flush() } catch (e: Exception) { log("Video write failed: ${e.message}"); return }
                    videoBytes.addAndGet(converted.size.toLong())
                }
                val n = videoFrames.incrementAndGet()
                if (n == 1L || n % 30L == 0L) {
                    log("Video frame #$n bytes=${converted.size} totalBytes=${videoBytes.get()}")
                }
            }
        }
        override fun onScreenStreamActive(type: Int, active: Boolean) {
            log("Screen stream active type=$type active=$active")
        }
        override fun onAudioStarted(id: AudioStreamId, format: AudioFormat, firstSample: Int) {
            log("Audio started id=$id format=$format firstSample=$firstSample")
            audioPlayer.onAudioStarted(id, format)
        }
        override fun onAudioRtp(id: AudioStreamId, format: AudioFormat, rtp: ByteArray, sample: Int) {
            audioPlayer.onAudioRtp(id, format, rtp)
            val n = audioPackets.incrementAndGet()
            if (n == 1L || n % 200L == 0L) {
                log("Audio RTP #$n id=$id format=$format sample=$sample bytes=${rtp.size}")
            }
        }
        override fun onAudioStopped(id: AudioStreamId) {
            log("Audio stopped id=$id")
            audioPlayer.onAudioStopped(id)
        }
    }

    val media: AirPlayMediaHandler = CarPlayMediaEngine(sink = mediaSink, microphoneEnabled = true)

    // --- MFi ---
    val mfi: MfiAuthenticator = LocalMfiAuthenticationClient.load(File(mfiDir)) { len ->
        log("MFi signed challenge len=$len")
    }
    log("MFi loaded successfully from $mfiDir")

    // --- Shared state ---
    val activeSessionRef = AtomicReference<AirPlaySession?>(null)
    val airPlayServerRef = AtomicReference<ServerSocket?>(null)
    val touchServerRef = AtomicReference<ServerSocket?>(null)
    val iap2SessionRef = AtomicReference<Iap2Session?>(null)

    val shutdownLatch = CountDownLatch(1)
    val shuttingDown = AtomicBoolean(false)
    fun shutdown() {
        if (!shuttingDown.compareAndSet(false, true)) return
        log("Shutting down... videoFrames=${videoFrames.get()} videoBytes=${videoBytes.get()} audioPackets=${audioPackets.get()}")
        try { activeSessionRef.get()?.close() } catch (e: Exception) { log("Session close: ${e.message}") }
        try { airPlayServerRef.get()?.close() } catch (_: Exception) {}
        try { touchServerRef.get()?.close() } catch (_: Exception) {}
        try { iap2SessionRef.get()?.close() } catch (e: Exception) { log("IAP2 close: ${e.message}") }
        try { audioPlayer.close() } catch (_: Exception) {}
        synchronized(videoLock) {
            try { videoOutput.flush() } catch (_: Exception) {}
            try { videoOutput.close() } catch (_: Exception) {}
        }
        log("Summary videoFrames=${videoFrames.get()} videoBytes=${videoBytes.get()} audioPackets=${audioPackets.get()}")
        shutdownLatch.countDown()
    }

    Runtime.getRuntime().addShutdownHook(thread(start = false, isDaemon = true, name = "shutdown-hook") {
        shutdown()
    })

    // --- AirPlay listener ---
    val listener = object : AirPlaySessionListener {
        override val wantsTrace: Boolean get() = false
        override fun onTcpAccepted(event: AirPlayTcpAccepted) { log("AirPlay TCP accepted: $event") }
        override fun onSessionActive(session: AirPlaySession) { log("AirPlay session active: $session") }
        override fun onSessionEnded(session: AirPlaySession) {
            log("AirPlay session ended: $session")
            activeSessionRef.compareAndSet(session, null)
        }
        override fun onEventConnectionMissing(session: AirPlaySession) { log("AirPlay event connection missing: $session") }
        override fun onVideoFrameRendered(session: AirPlaySession) { /* counted in MediaSink */ }
        override fun onTransportError(message: String) { log("AirPlay transport error: $message") }
        override fun onDeviceInfo(session: AirPlaySession, info: AirPlayDeviceInfo) { log("AirPlay device info: $info") }
        override fun onCommand(session: AirPlaySession, type: String, params: Map<String, Any?>) {
            log("AirPlay CMD type=$type params=$params")
        }
        override fun onDebugLog(message: String) { log("AirPlay: $message") }
    }

    // --- AirPlay server ---
    thread(isDaemon = true, name = "airplay-server") {
        try {
            val ss = ServerSocket()
            ss.reuseAddress = true
            ss.bind(java.net.InetSocketAddress(InetAddress.getByName("::"), airplayPort))
            airPlayServerRef.set(ss)
            log("AirPlay listening on [::]:$airplayPort")
            while (!shuttingDown.get()) {
                val socket = try { ss.accept() } catch (e: SocketException) { break } catch (e: Exception) { log("AirPlay accept error: ${e.message}"); continue }
                log("AirPlay accepted from ${socket.remoteSocketAddress}")
                try { activeSessionRef.get()?.close() } catch (e: Exception) { log("Previous session close: ${e.message}") }
                val config = AirPlayConfig(
                    deviceName = "IS01CarPlay",
                    deviceId = deviceId,
                    btMac = deviceId,
                    sourceVersion = "950.7.1",
                    main = AirPlayDisplayConfig(
                        widthPixels = width,
                        heightPixels = height,
                        fps = fps,
                        mainDisplayCornerMasks = false
                    ),
                    port = airplayPort,
                    hevc = false,
                    // Always advertise audio output + microphone input so iOS opens CarPlay audio streams.
                    // Local routing (mac / is01 / off) is controlled dynamically by CarPlayAudioPlayer.
                    disableAudioOutput = false,
                    mainBufferedAudio = false,
                    microphone = true,
                    manufacturer = "xcertplay",
                    model = "xcertplay",
                    oemLabel = "xcertplay"
                )
                val session = AirPlaySession(socket, config, identity, pairings, mfi, listener, media)
                activeSessionRef.set(session)
                thread(isDaemon = true, name = "airplay-session") {
                    try { session.start() } catch (e: Exception) { log("AirPlay session error: ${e.message}") }
                }
            }
        } catch (e: Exception) {
            log("AirPlay server failed: ${e.message}")
        }
    }

    // --- Touch server ---
    thread(isDaemon = true, name = "touch-server") {
        try {
            val ss = ServerSocket(touchPort, 50, InetAddress.getByName("127.0.0.1"))
            touchServerRef.set(ss)
            log("Touch server listening on 127.0.0.1:$touchPort")
            while (!shuttingDown.get()) {
                val socket = try { ss.accept() } catch (e: SocketException) { break } catch (e: Exception) { log("Touch accept error: ${e.message}"); continue }
                thread(isDaemon = true, name = "touch-client") {
                    try {
                        socket.getInputStream().bufferedReader().useLines { lines ->
                            for (line in lines) {
                                val parts = line.trim().split(Regex("\\s+"))
                                if (parts.size == 5 && parts[0] == "TOUCH") {
                                    val id = parts[1].toIntOrNull() ?: continue
                                    val x = parts[2].toDoubleOrNull() ?: continue
                                    val y = parts[3].toDoubleOrNull() ?: continue
                                    val down = parts[4] == "1"
                                    val ok = activeSessionRef.get()?.sendTouch(listOf(AirPlayContact(id, x, y, down)))
                                    log("Touch id=$id x=$x y=$y down=$down -> $ok")
                                } else if (parts.size >= 2 && parts[0] == "AUDIO") {
                                    audioPlayer.setMode(parts[1])
                                }
                            }
                        }
                    } catch (e: Exception) {
                        log("Touch client error: ${e.message}")
                    } finally {
                        try { socket.close() } catch (_: Exception) {}
                    }
                }
            }
        } catch (e: Exception) {
            log("Touch server failed: ${e.message}")
        }
    }

    // --- IAP2 / Wired control worker ---
    thread(isDaemon = true, name = "iap2-worker") {
        try {
            log("Connecting to carkit 127.0.0.1:$carkitPort")
            val stream = TcpDuplexByteStream("127.0.0.1", carkitPort)
            val csm = Iap2Session.open(
                underlying = stream,
                traceContext = "wired",
                onTrace = { msg ->
                    if (!msg.contains("cert", ignoreCase = true) && !msg.contains("challenge", ignoreCase = true)) {
                        log("IAP2: $msg")
                    }
                },
                onArtwork = { artwork: Iap2ArtworkTransfer -> log("IAP2 artwork: id=${artwork.id} bytes=${artwork.bytes.size}") }
            )
            iap2SessionRef.set(csm)
            val ready = try { csm.awaitReady(5000) } catch (e: Exception) { log("awaitReady error: ${e.message}"); false }
            log("IAP2 session ready: $ready")
            val identification = Iap2IdentificationConfig(
                name = "IS01CarPlay",
                modelIdentifier = "IS01-Mac",
                manufacturer = "IS01Lab",
                serialNumber = "IS01-" + deviceId.replace(":", ""),
                firmwareVersion = "0.1.0",
                hardwareVersion = "1.0",
                carPlayUsbInterfaceNumber = usbInterface
            )
            val endpoint = Iap2WiredCarPlayEndpoint(
                ipv6Addresses = listOf(ipv6Literal),
                airPlayPort = airplayPort,
                publicKey = identity.publicKeyHex,
                sourceVersion = "950.7.1",
                deviceIdentifier = ncmHostMac
            )
            val result = Iap2WiredControlClient(csm, Iap2MfiAuthenticationClient(mfi)).run(
                identification = identification,
                endpoint = endpoint,
                availableCurrentMilliAmps = currentMa,
                timeoutMillis = Iap2WiredControlClient.NO_TIMEOUT_MILLIS,
                onProgress = { log("CTRL: $it") }
            )
            log("Control result: $result")
        } catch (e: Exception) {
            log("IAP2 worker failed: ${e.message}")
        }
    }

    if (maxSeconds > 0) {
        thread(isDaemon = true, name = "max-seconds-timer") {
            Thread.sleep(maxSeconds * 1000L)
            log("Max seconds reached ($maxSeconds), shutting down")
            shutdown()
        }
    }

    log("MacCarPlayMain running airplayPort=$airplayPort touchPort=$touchPort width=$width height=$height fps=$fps currentMa=$currentMa")
    try {
        shutdownLatch.await()
    } catch (_: InterruptedException) {
        log("Interrupted")
    }
    exitProcess(0)
}
