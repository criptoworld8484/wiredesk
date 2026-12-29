package com.wiredesk.client.ui

import android.content.Context
import android.util.AttributeSet
import android.view.KeyEvent
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import android.view.inputmethod.InputConnectionWrapper
import androidx.appcompat.widget.AppCompatEditText
import com.wiredesk.client.protocol.KeySyms

/**
 * Hidden EditText bridge that reliably captures Android soft keyboard events,
 * including Backspace on an empty buffer, Enter, and full UTF-8 committed text.
 */
class KeyboardBridgeEditText @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : AppCompatEditText(context, attrs) {

    interface KeyboardListener {
        fun onTextCommitted(text: String)
        fun onSpecialKey(keysym: Int)
    }

    var keyboardListener: KeyboardListener? = null

    override fun onCreateInputConnection(outAttrs: EditorInfo): InputConnection {
        outAttrs.imeOptions =
            EditorInfo.IME_ACTION_NONE or
            EditorInfo.IME_FLAG_NO_EXTRACT_UI or
            EditorInfo.IME_FLAG_NO_FULLSCREEN
        val base = super.onCreateInputConnection(outAttrs)
        return BridgeInputConnection(base)
    }

    private inner class BridgeInputConnection(
        target: InputConnection?,
    ) : InputConnectionWrapper(target, true) {

        override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
            if (!text.isNullOrEmpty()) {
                keyboardListener?.onTextCommitted(text.toString())
            }
            return true
        }

        override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
            if (beforeLength > 0) {
                repeat(beforeLength) {
                    keyboardListener?.onSpecialKey(KeySyms.BACKSPACE)
                }
            } else if (beforeLength == 0 && afterLength == 0) {
                keyboardListener?.onSpecialKey(KeySyms.BACKSPACE)
            }
            return true
        }

        override fun performEditorAction(editorAction: Int): Boolean {
            keyboardListener?.onSpecialKey(KeySyms.RETURN)
            return true
        }

        override fun sendKeyEvent(event: KeyEvent): Boolean {
            if (event.action == KeyEvent.ACTION_DOWN) {
                when (event.keyCode) {
                    KeyEvent.KEYCODE_DEL -> {
                        keyboardListener?.onSpecialKey(KeySyms.BACKSPACE)
                        return true
                    }
                    KeyEvent.KEYCODE_FORWARD_DEL -> {
                        keyboardListener?.onSpecialKey(KeySyms.DELETE)
                        return true
                    }
                    KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> {
                        keyboardListener?.onSpecialKey(KeySyms.RETURN)
                        return true
                    }
                    KeyEvent.KEYCODE_TAB -> {
                        keyboardListener?.onSpecialKey(KeySyms.TAB)
                        return true
                    }
                    KeyEvent.KEYCODE_ESCAPE -> {
                        keyboardListener?.onSpecialKey(KeySyms.ESCAPE)
                        return true
                    }
                    else -> {
                        val unicode = event.unicodeChar
                        if (unicode >= 0x20) {
                            keyboardListener?.onTextCommitted(unicode.toChar().toString())
                            return true
                        }
                    }
                }
            }
            return true
        }
    }
}
