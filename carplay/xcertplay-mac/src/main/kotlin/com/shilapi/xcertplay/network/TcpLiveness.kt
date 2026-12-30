package com.shilapi.xcertplay.network

import java.net.Socket

object TcpLiveness {
    fun configure(socket: Socket, onDiagnostic: (String) -> Unit = {}) {
        runCatching {
            socket.tcpNoDelay = true
            socket.keepAlive = true
        }.onFailure {
            onDiagnostic("TcpLiveness configure skipped: ${it.message}")
        }
    }
}
