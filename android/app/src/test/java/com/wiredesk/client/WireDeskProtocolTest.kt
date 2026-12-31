package com.wiredesk.client.protocol

import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class WireDeskProtocolTest {

    @Test
    fun parseVideoFrame_validBigEndianHeader() {
        val jpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x11, 0x22, 0xFF.toByte(), 0xD9.toByte())
        // magic=0x01, width=1920 (0x0780), height=1080 (0x0438), seq=0x00010203
        val header = byteArrayOf(
            0x01,
            0x07, 0x80.toByte(),
            0x04, 0x38,
            0x00, 0x01, 0x02, 0x03,
        )
        val frame = WireDeskProtocol.parseVideoFrame(header + jpeg)
        assertNotNull(frame)
        assertEquals(1920, frame!!.width)
        assertEquals(1080, frame.height)
        assertEquals(0x00010203L, frame.sequence)
        assertArrayEquals(jpeg, frame.jpegBytes)
    }

    @Test
    fun parseVideoFrame_rejectsTruncatedAndWrongMagic() {
        assertNull(WireDeskProtocol.parseVideoFrame(byteArrayOf(0x01, 0x00, 0x01)))
        assertNull(WireDeskProtocol.parseVideoFrame(ByteArray(12) { 0x02 }))
    }

    @Test
    fun encodeAuthAndSettings_produceExpectedJson() {
        val auth = JSONObject(WireDeskProtocol.encodeAuth("my-token"))
        assertEquals("auth", auth.getString("type"))
        assertEquals("my-token", auth.getString("token"))

        val settings = JSONObject(WireDeskProtocol.encodeSettings(20, 70, 1280))
        assertEquals("settings", settings.getString("type"))
        assertEquals(20, settings.getInt("fps"))
        assertEquals(70, settings.getInt("quality"))
        assertEquals(1280, settings.getInt("max_width"))
    }

    @Test
    fun encodeMouseAndKeyboardMessages_produceExpectedJson() {
        val abs = JSONObject(WireDeskProtocol.encodeMouseMoveAbs(1.5f, -0.2f))
        assertEquals("mouse_move_abs", abs.getString("type"))
        assertEquals(1.0, abs.getDouble("x"), 1e-6)
        assertEquals(0.0, abs.getDouble("y"), 1e-6)

        val rel = JSONObject(WireDeskProtocol.encodeMouseMoveRel(12.5f, -3.5f))
        assertEquals("mouse_move_rel", rel.getString("type"))
        assertEquals(12.5, rel.getDouble("dx"), 1e-6)
        assertEquals(-3.5, rel.getDouble("dy"), 1e-6)

        val btn = JSONObject(WireDeskProtocol.encodeMouseButton("right", true))
        assertEquals("mouse_button", btn.getString("type"))
        assertEquals("right", btn.getString("button"))
        assertEquals(true, btn.getBoolean("down"))

        val scroll = JSONObject(WireDeskProtocol.encodeMouseScroll(0, -2))
        assertEquals("mouse_scroll", scroll.getString("type"))
        assertEquals(-2, scroll.getInt("dy"))

        val key = JSONObject(WireDeskProtocol.encodeKey(KeySyms.RETURN, true))
        assertEquals("key", key.getString("type"))
        assertEquals(0xFF0D, key.getInt("keysym"))
        assertEquals(true, key.getBoolean("down"))

        val text = JSONObject(WireDeskProtocol.encodeText("Hola ñ!"))
        assertEquals("text", text.getString("type"))
        assertEquals("Hola ñ!", text.getString("text"))

        val ping = JSONObject(WireDeskProtocol.encodePing(12345L))
        assertEquals("ping", ping.getString("type"))
        assertEquals(12345L, ping.getLong("ts"))

        val ack = JSONObject(WireDeskProtocol.encodeFrameAck(77L))
        assertEquals("frame_ack", ack.getString("type"))
        assertEquals(77L, ack.getLong("seq"))
    }
}
