package com.wiredesk.client.net

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Handler
import android.os.Looper
import com.wiredesk.client.model.QualityPreset
import com.wiredesk.client.protocol.WireDeskProtocol
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONObject
import java.net.InetAddress
import java.net.Socket
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import javax.net.SocketFactory

enum class ConnectionState {
    DISCONNECTED,
    CONNECTING,
    AUTHENTICATING,
    CONNECTED,
    ERROR,
}

class WireDeskClient(
    private val host: String,
    private val port: Int,
    private val token: String,
    private val initialPreset: QualityPreset,
    private val listener: Listener,
) {
    interface Listener {
        fun onStateChanged(state: ConnectionState, message: String? = null)
        fun onFrame(bitmap: Bitmap)
        fun onLatencyUpdated(rttMs: Long)
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val decodeExecutor = Executors.newSingleThreadExecutor()
    private val decoding = AtomicBoolean(false)
    private val pendingFrame = AtomicReference<ByteArray?>(null)
    private val pingScheduler: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor()

    private val noDelaySocketFactory = object : SocketFactory() {
        private val delegate = SocketFactory.getDefault()

        private fun configure(socket: Socket): Socket {
            socket.tcpNoDelay = true
            return socket
        }

        override fun createSocket(): Socket = configure(delegate.createSocket())

        override fun createSocket(host: String?, port: Int): Socket =
            configure(delegate.createSocket(host, port))

        override fun createSocket(host: String?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
            configure(delegate.createSocket(host, port, localHost, localPort))

        override fun createSocket(host: InetAddress?, port: Int): Socket =
            configure(delegate.createSocket(host, port))

        override fun createSocket(address: InetAddress?, port: Int, localAddress: InetAddress?, localPort: Int): Socket =
            configure(delegate.createSocket(address, port, localAddress, localPort))
    }

    private val okHttp = OkHttpClient.Builder()
        .socketFactory(noDelaySocketFactory)
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    @Volatile
    private var webSocket: WebSocket? = null

    @Volatile
    private var authenticated = false

    @Volatile
    private var closedByUser = false

    fun connect() {
        closedByUser = false
        notifyState(ConnectionState.CONNECTING)
        val url = "ws://$host:$port/ws"
        val request = Request.Builder().url(url).build()
        webSocket = okHttp.newWebSocket(request, socketListener)
    }

    fun disconnect() {
        closedByUser = true
        authenticated = false
        pingScheduler.shutdownNow()
        webSocket?.close(1000, "client disconnect")
        webSocket = null
        decodeExecutor.shutdownNow()
        okHttp.dispatcher.executorService.shutdown()
        notifyState(ConnectionState.DISCONNECTED)
    }

    fun sendMouseMoveAbs(nx: Float, ny: Float) {
        sendText(WireDeskProtocol.encodeMouseMoveAbs(nx, ny))
    }

    fun sendMouseMoveRel(dx: Float, dy: Float) {
        sendText(WireDeskProtocol.encodeMouseMoveRel(dx, dy))
    }

    fun sendMouseButton(button: String, down: Boolean) {
        sendText(WireDeskProtocol.encodeMouseButton(button, down))
    }

    fun sendMouseClick(button: String) {
        sendMouseButton(button, true)
        sendMouseButton(button, false)
    }

    fun sendMouseScroll(dx: Int, dy: Int) {
        sendText(WireDeskProtocol.encodeMouseScroll(dx, dy))
    }

    fun sendKey(keysym: Int, down: Boolean) {
        sendText(WireDeskProtocol.encodeKey(keysym, down))
    }

    fun sendKeyTap(keysym: Int) {
        sendKey(keysym, true)
        sendKey(keysym, false)
    }

    fun sendKeyCombo(modifiers: List<Int>, keysym: Int) {
        modifiers.forEach { sendKey(it, true) }
        sendKeyTap(keysym)
        modifiers.asReversed().forEach { sendKey(it, false) }
    }

    fun sendTextInput(text: String) {
        if (text.isNotEmpty()) {
            sendText(WireDeskProtocol.encodeText(text))
        }
    }

    fun sendSettings(preset: QualityPreset) {
        sendText(WireDeskProtocol.encodeSettings(preset.fps, preset.quality, preset.maxWidth))
    }

    fun sendFrameAck(seq: Long) {
        sendText(WireDeskProtocol.encodeFrameAck(seq))
    }

    private fun sendText(payload: String) {
        if (authenticated) {
            webSocket?.send(payload)
        }
    }

    private fun notifyState(state: ConnectionState, message: String? = null) {
        mainHandler.post { listener.onStateChanged(state, message) }
    }

    private fun startPingLoop() {
        pingScheduler.scheduleAtFixedRate(
            {
                if (authenticated) {
                    webSocket?.send(WireDeskProtocol.encodePing(System.currentTimeMillis()))
                }
            },
            1,
            3,
            TimeUnit.SECONDS,
        )
    }

    private fun enqueueFrame(rawBytes: ByteArray) {
        pendingFrame.set(rawBytes)
        if (decoding.compareAndSet(false, true)) {
            decodeExecutor.execute(::drainDecodeQueue)
        }
    }

    private fun drainDecodeQueue() {
        try {
            while (true) {
                val raw = pendingFrame.getAndSet(null) ?: break
                val frame = WireDeskProtocol.parseVideoFrame(raw) ?: continue
                val opts = BitmapFactory.Options().apply {
                    inPreferredConfig = Bitmap.Config.ARGB_8888
                }
                val bmp = BitmapFactory.decodeByteArray(frame.jpegBytes, 0, frame.jpegBytes.size, opts)
                sendFrameAck(frame.sequence)
                if (bmp != null) {
                    mainHandler.post { listener.onFrame(bmp) }
                }
            }
        } finally {
            decoding.set(false)
            if (pendingFrame.get() != null && decoding.compareAndSet(false, true)) {
                decodeExecutor.execute(::drainDecodeQueue)
            }
        }
    }

    private val socketListener = object : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            notifyState(ConnectionState.AUTHENTICATING)
            webSocket.send(WireDeskProtocol.encodeAuth(token))
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            val json = try {
                JSONObject(text)
            } catch (_: Exception) {
                return
            }
            when (json.optString("type")) {
                "auth_ok" -> {
                    authenticated = true
                    sendSettings(initialPreset)
                    notifyState(ConnectionState.CONNECTED)
                    startPingLoop()
                }
                "auth_error" -> {
                    val reason = json.optString("reason", "Authentication failed")
                    notifyState(ConnectionState.ERROR, reason)
                }
                "pong" -> {
                    val ts = json.optLong("ts", 0L)
                    if (ts > 0L) {
                        val rtt = (System.currentTimeMillis() - ts).coerceAtLeast(0L)
                        mainHandler.post { listener.onLatencyUpdated(rtt) }
                    }
                }
            }
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            if (authenticated) {
                enqueueFrame(bytes.toByteArray())
            }
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(code, reason)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
            authenticated = false
            if (!closedByUser) {
                val msg = if (reason.isNotBlank()) reason else "Connection closed ($code)"
                notifyState(ConnectionState.ERROR, msg)
            }
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            authenticated = false
            if (!closedByUser) {
                notifyState(ConnectionState.ERROR, t.message ?: "Connection failed")
            }
        }
    }
}
