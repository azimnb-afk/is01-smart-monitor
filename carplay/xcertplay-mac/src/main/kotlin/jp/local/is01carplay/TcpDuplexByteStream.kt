package jp.local.is01carplay

import com.shilapi.xcertplay.transport.BlockingDuplexByteStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.Socket
import java.net.SocketTimeoutException

class TcpDuplexByteStream(
    host: String,
    port: Int,
    connectTimeoutMs: Int = 5000
) : BlockingDuplexByteStream {

    private val socket = Socket()
    private val outputStream: OutputStream
    private val inputStream: InputStream

    init {
        socket.tcpNoDelay = true
        socket.connect(java.net.InetSocketAddress(host, port), connectTimeoutMs)
        outputStream = socket.getOutputStream()
        inputStream = socket.getInputStream()
    }

    @Synchronized
    override fun send(data: ByteArray) {
        outputStream.write(data)
        outputStream.flush()
    }

    override fun recv(maxBytes: Int, timeoutMillis: Long): ByteArray? {
        socket.soTimeout = timeoutMillis.coerceIn(1L, Int.MAX_VALUE.toLong()).toInt()
        val buf = ByteArray(maxBytes)
        val n = try {
            inputStream.read(buf)
        } catch (e: SocketTimeoutException) {
            return null
        }
        return when {
            n == -1 -> ByteArray(0)
            else -> buf.copyOf(n)
        }
    }

    override fun close() {
        try {
            socket.close()
        } catch (e: IOException) {
            // ignore
        }
    }
}
