package com.wiredesk.client.protocol

import org.json.JSONObject

object WireDeskProtocol {
    const val FRAME_MAGIC_JPEG: Byte = 0x01
    const val FRAME_HEADER_SIZE = 9

    data class VideoFrame(
        val width: Int,
        val height: Int,
        val sequence: Long,
        val jpegBytes: ByteArray,
    )

    fun parseVideoFrame(bytes: ByteArray): VideoFrame? {
        if (bytes.size < FRAME_HEADER_SIZE) return null
        if (bytes[0] != FRAME_MAGIC_JPEG) return null

        val width = ((bytes[1].toInt() and 0xFF) shl 8) or (bytes[2].toInt() and 0xFF)
        val height = ((bytes[3].toInt() and 0xFF) shl 8) or (bytes[4].toInt() and 0xFF)
        val seq =
            ((bytes[5].toLong() and 0xFF) shl 24) or
                ((bytes[6].toLong() and 0xFF) shl 16) or
                ((bytes[7].toLong() and 0xFF) shl 8) or
                (bytes[8].toLong() and 0xFF)
        val payload = bytes.copyOfRange(FRAME_HEADER_SIZE, bytes.size)
        return VideoFrame(width = width, height = height, sequence = seq, jpegBytes = payload)
    }

    fun encodeAuth(token: String): String =
        JSONObject()
            .put("type", "auth")
            .put("token", token)
            .toString()

    fun encodeMouseMoveAbs(nx: Float, ny: Float): String =
        JSONObject()
            .put("type", "mouse_move_abs")
            .put("x", nx.coerceIn(0f, 1f).toDouble())
            .put("y", ny.coerceIn(0f, 1f).toDouble())
            .toString()

    fun encodeMouseMoveRel(dx: Float, dy: Float): String =
        JSONObject()
            .put("type", "mouse_move_rel")
            .put("dx", dx.toDouble())
            .put("dy", dy.toDouble())
            .toString()

    fun encodeMouseButton(button: String, down: Boolean): String =
        JSONObject()
            .put("type", "mouse_button")
            .put("button", button)
            .put("down", down)
            .toString()

    fun encodeMouseScroll(dx: Int, dy: Int): String =
        JSONObject()
            .put("type", "mouse_scroll")
            .put("dx", dx)
            .put("dy", dy)
            .toString()

    fun encodeKey(keysym: Int, down: Boolean): String =
        JSONObject()
            .put("type", "key")
            .put("keysym", keysym)
            .put("down", down)
            .toString()

    fun encodeText(text: String): String =
        JSONObject()
            .put("type", "text")
            .put("text", text)
            .toString()

    fun encodeSettings(fps: Int, quality: Int, maxWidth: Int): String =
        JSONObject()
            .put("type", "settings")
            .put("fps", fps)
            .put("quality", quality)
            .put("max_width", maxWidth)
            .toString()

    fun encodePing(tsMillis: Long): String =
        JSONObject()
            .put("type", "ping")
            .put("ts", tsMillis)
            .toString()

    fun encodeFrameAck(seq: Long): String =
        JSONObject()
            .put("type", "frame_ack")
            .put("seq", seq)
            .toString()
}

object KeySyms {
    const val BACKSPACE = 0xFF08
    const val TAB = 0xFF09
    const val RETURN = 0xFF0D
    const val ESCAPE = 0xFF1B
    const val DELETE = 0xFFFF

    const val HOME = 0xFF50
    const val LEFT = 0xFF51
    const val UP = 0xFF52
    const val RIGHT = 0xFF53
    const val DOWN = 0xFF54
    const val PAGE_UP = 0xFF55
    const val PAGE_DOWN = 0xFF56
    const val END = 0xFF57

    const val SHIFT_L = 0xFFE1
    const val CTRL_L = 0xFFE3
    const val ALT_L = 0xFFE9
    const val SUPER_L = 0xFFEB

    const val F1 = 0xFFBE
    const val F2 = 0xFFBF
    const val F3 = 0xFFC0
    const val F4 = 0xFFC1
    const val F5 = 0xFFC2
    const val F6 = 0xFFC3
    const val F7 = 0xFFC4
    const val F8 = 0xFFC5
    const val F9 = 0xFFC6
    const val F10 = 0xFFC7
    const val F11 = 0xFFC8
    const val F12 = 0xFFC9
}
