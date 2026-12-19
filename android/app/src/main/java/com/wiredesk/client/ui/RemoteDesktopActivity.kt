package com.wiredesk.client.ui

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Bitmap
import android.os.Bundle
import android.view.View
import android.view.inputmethod.InputMethodManager
import android.widget.LinearLayout
import android.widget.PopupMenu
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.google.android.material.button.MaterialButton
import com.wiredesk.client.R
import com.wiredesk.client.model.QualityPreset
import com.wiredesk.client.net.ConnectionState
import com.wiredesk.client.net.WireDeskClient
import com.wiredesk.client.protocol.KeySyms

class RemoteDesktopActivity : AppCompatActivity() {

    private lateinit var client: WireDeskClient
    private lateinit var remoteCanvas: RemoteCanvasView
    private lateinit var keyboardBridge: KeyboardBridgeEditText
    private lateinit var tvStatus: TextView
    private lateinit var statusOverlay: View
    private lateinit var progressConnecting: ProgressBar
    private lateinit var tvOverlayMessage: TextView
    private lateinit var hudBar: View
    private lateinit var btnShowHud: MaterialButton
    private lateinit var btnMode: MaterialButton
    private lateinit var btnResetZoom: MaterialButton
    private lateinit var specialKeysBar: View
    private lateinit var specialKeysRow: LinearLayout

    private var ctrlSticky = false
    private var altSticky = false
    private var superSticky = false
    private val modifierButtons = mutableMapOf<Int, MaterialButton>()
    private var currentPreset = QualityPreset.BALANCED

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_remote_desktop)
        enableImmersiveMode()

        val host = intent.getStringExtra(EXTRA_HOST).orEmpty()
        val port = intent.getIntExtra(EXTRA_PORT, 5909)
        val token = intent.getStringExtra(EXTRA_TOKEN).orEmpty()
        currentPreset = QualityPreset.fromName(intent.getStringExtra(EXTRA_QUALITY))

        remoteCanvas = findViewById(R.id.remoteCanvas)
        keyboardBridge = findViewById(R.id.keyboardBridge)
        tvStatus = findViewById(R.id.tvStatus)
        statusOverlay = findViewById(R.id.statusOverlay)
        progressConnecting = findViewById(R.id.progressConnecting)
        tvOverlayMessage = findViewById(R.id.tvOverlayMessage)
        hudBar = findViewById(R.id.hudBar)
        btnShowHud = findViewById(R.id.btnShowHud)
        btnMode = findViewById(R.id.btnMode)
        btnResetZoom = findViewById(R.id.btnResetZoom)
        specialKeysBar = findViewById(R.id.specialKeysBar)
        specialKeysRow = findViewById(R.id.specialKeysRow)

        client = WireDeskClient(host, port, token, currentPreset, clientListener)

        remoteCanvas.inputListener = object : RemoteCanvasView.InputListener {
            override fun onMoveAbs(nx: Float, ny: Float) = client.sendMouseMoveAbs(nx, ny)
            override fun onMoveRel(dx: Float, dy: Float) = client.sendMouseMoveRel(dx, dy)
            override fun onButton(button: String, down: Boolean) = client.sendMouseButton(button, down)
            override fun onScroll(dx: Int, dy: Int) = client.sendMouseScroll(dx, dy)
        }

        keyboardBridge.keyboardListener = object : KeyboardBridgeEditText.KeyboardListener {
            override fun onTextCommitted(text: String) {
                val mods = activeModifiers()
                if (mods.isNotEmpty() && text.length == 1) {
                    client.sendKeyCombo(mods, text[0].lowercaseChar().code)
                    clearStickyModifiers()
                } else {
                    client.sendTextInput(text)
                }
            }

            override fun onSpecialKey(keysym: Int) {
                sendWithStickyModifiers(keysym)
            }
        }

        wireToolbarButtons()
        buildSpecialKeysBar()

        Toast.makeText(this, getString(R.string.hint_touch_gestures), Toast.LENGTH_LONG).show()
        client.connect()
    }

    private fun wireToolbarButtons() {
        remoteCanvas.onZoomChanged = { scale ->
            if (scale > 1.02f) {
                btnResetZoom.text = "%.1fx".format(scale)
                btnResetZoom.visibility = View.VISIBLE
            } else {
                btnResetZoom.visibility = View.GONE
            }
        }

        btnResetZoom.setOnClickListener {
            remoteCanvas.resetZoom()
        }

        btnMode.setOnClickListener {
            if (remoteCanvas.inputMode == RemoteCanvasView.InputMode.TOUCHPAD) {
                remoteCanvas.inputMode = RemoteCanvasView.InputMode.DIRECT
                btnMode.text = getString(R.string.mode_direct)
            } else {
                remoteCanvas.inputMode = RemoteCanvasView.InputMode.TOUCHPAD
                btnMode.text = getString(R.string.mode_touchpad)
            }
        }

        findViewById<MaterialButton>(R.id.btnRightClick).setOnClickListener {
            client.sendMouseClick("right")
        }

        findViewById<MaterialButton>(R.id.btnKeyboard).setOnClickListener {
            toggleSoftKeyboard()
        }

        findViewById<MaterialButton>(R.id.btnSpecialKeys).setOnClickListener {
            specialKeysBar.visibility =
                if (specialKeysBar.visibility == View.VISIBLE) View.GONE else View.VISIBLE
        }

        findViewById<MaterialButton>(R.id.btnQuality).setOnClickListener { anchor ->
            showQualityMenu(anchor)
        }

        findViewById<MaterialButton>(R.id.btnHideHud).setOnClickListener {
            hudBar.visibility = View.GONE
            btnShowHud.visibility = View.VISIBLE
        }

        btnShowHud.setOnClickListener {
            hudBar.visibility = View.VISIBLE
            btnShowHud.visibility = View.GONE
        }

        findViewById<MaterialButton>(R.id.btnDisconnect).setOnClickListener {
            disconnectAndClose()
        }

        findViewById<MaterialButton>(R.id.btnOverlayDisconnect).setOnClickListener {
            disconnectAndClose()
        }
    }

    private fun disconnectAndClose() {
        client.disconnect()
        finish()
    }

    private fun buildSpecialKeysBar() {
        val marginPx = (4 * resources.displayMetrics.density).toInt()
        fun addBtn(label: String, onClick: () -> Unit): MaterialButton {
            val btn = MaterialButton(this).apply {
                text = label
                textSize = 12f
                isAllCaps = false
                minWidth = 0
                minimumWidth = 0
                insetTop = 0
                insetBottom = 0
                cornerRadius = (8 * resources.displayMetrics.density).toInt()
                setPadding(24, 8, 24, 8)
                backgroundTintList = ColorStateList.valueOf(
                    ContextCompat.getColor(this@RemoteDesktopActivity, R.color.key_bg),
                )
                setTextColor(ContextCompat.getColor(this@RemoteDesktopActivity, R.color.text_primary))
                setOnClickListener { onClick() }
            }
            val lp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                (38 * resources.displayMetrics.density).toInt(),
            ).apply {
                marginEnd = marginPx
            }
            specialKeysRow.addView(btn, lp)
            return btn
        }

        addBtn("Esc") { sendWithStickyModifiers(KeySyms.ESCAPE) }
        addBtn("Tab") { sendWithStickyModifiers(KeySyms.TAB) }
        modifierButtons[KeySyms.CTRL_L] = addBtn("Ctrl") {
            ctrlSticky = !ctrlSticky
            updateModifierStyles()
        }
        modifierButtons[KeySyms.ALT_L] = addBtn("Alt") {
            altSticky = !altSticky
            updateModifierStyles()
        }
        modifierButtons[KeySyms.SUPER_L] = addBtn("Super") {
            superSticky = !superSticky
            updateModifierStyles()
        }
        addBtn("←") { sendWithStickyModifiers(KeySyms.LEFT) }
        addBtn("↑") { sendWithStickyModifiers(KeySyms.UP) }
        addBtn("↓") { sendWithStickyModifiers(KeySyms.DOWN) }
        addBtn("→") { sendWithStickyModifiers(KeySyms.RIGHT) }
        addBtn("Del") { sendWithStickyModifiers(KeySyms.DELETE) }
        addBtn("Home") { sendWithStickyModifiers(KeySyms.HOME) }
        addBtn("End") { sendWithStickyModifiers(KeySyms.END) }
        addBtn("PgUp") { sendWithStickyModifiers(KeySyms.PAGE_UP) }
        addBtn("PgDn") { sendWithStickyModifiers(KeySyms.PAGE_DOWN) }
        addBtn("Ctrl+C") { client.sendKeyCombo(listOf(KeySyms.CTRL_L), 'c'.code) }
        addBtn("Ctrl+V") { client.sendKeyCombo(listOf(KeySyms.CTRL_L), 'v'.code) }
        addBtn("Alt+Tab") { client.sendKeyCombo(listOf(KeySyms.ALT_L), KeySyms.TAB) }
    }

    private fun activeModifiers(): List<Int> = buildList {
        if (ctrlSticky) add(KeySyms.CTRL_L)
        if (altSticky) add(KeySyms.ALT_L)
        if (superSticky) add(KeySyms.SUPER_L)
    }

    private fun clearStickyModifiers() {
        ctrlSticky = false
        altSticky = false
        superSticky = false
        updateModifierStyles()
    }

    private fun updateModifierStyles() {
        val activeColor = ContextCompat.getColor(this, R.color.key_active)
        val idleColor = ContextCompat.getColor(this, R.color.key_bg)
        modifierButtons[KeySyms.CTRL_L]?.backgroundTintList =
            ColorStateList.valueOf(if (ctrlSticky) activeColor else idleColor)
        modifierButtons[KeySyms.ALT_L]?.backgroundTintList =
            ColorStateList.valueOf(if (altSticky) activeColor else idleColor)
        modifierButtons[KeySyms.SUPER_L]?.backgroundTintList =
            ColorStateList.valueOf(if (superSticky) activeColor else idleColor)
    }

    private fun sendWithStickyModifiers(keysym: Int) {
        val mods = activeModifiers()
        if (mods.isNotEmpty()) {
            client.sendKeyCombo(mods, keysym)
            clearStickyModifiers()
        } else {
            client.sendKeyTap(keysym)
        }
    }

    private fun toggleSoftKeyboard() {
        val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager
        keyboardBridge.requestFocus()
        imm.showSoftInput(keyboardBridge, InputMethodManager.SHOW_IMPLICIT)
    }

    private fun showQualityMenu(anchor: View) {
        val menu = PopupMenu(this, anchor)
        menu.menu.add(0, 0, 0, getString(R.string.quality_low))
        menu.menu.add(0, 1, 1, getString(R.string.quality_balanced))
        menu.menu.add(0, 2, 2, getString(R.string.quality_high))
        menu.setOnMenuItemClickListener { item ->
            currentPreset = when (item.itemId) {
                0 -> QualityPreset.LOW
                2 -> QualityPreset.HIGH
                else -> QualityPreset.BALANCED
            }
            client.sendSettings(currentPreset)
            true
        }
        menu.show()
    }

    private fun enableImmersiveMode() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.hide(WindowInsetsCompat.Type.systemBars())
        controller.systemBarsBehavior =
            WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
    }

    private val clientListener = object : WireDeskClient.Listener {
        override fun onStateChanged(state: ConnectionState, message: String?) {
            when (state) {
                ConnectionState.CONNECTING -> {
                    statusOverlay.visibility = View.VISIBLE
                    progressConnecting.visibility = View.VISIBLE
                    tvOverlayMessage.text = getString(R.string.status_connecting)
                    tvStatus.text = "…"
                    tvStatus.setTextColor(ContextCompat.getColor(this@RemoteDesktopActivity, R.color.accent_amber))
                }
                ConnectionState.AUTHENTICATING -> {
                    tvOverlayMessage.text = getString(R.string.status_authenticating)
                    tvStatus.text = "Auth"
                }
                ConnectionState.CONNECTED -> {
                    statusOverlay.visibility = View.GONE
                    tvStatus.text = "OK"
                    tvStatus.setTextColor(ContextCompat.getColor(this@RemoteDesktopActivity, R.color.accent_green))
                }
                ConnectionState.ERROR -> {
                    statusOverlay.visibility = View.VISIBLE
                    progressConnecting.visibility = View.GONE
                    tvOverlayMessage.text = message ?: "Connection error"
                    tvStatus.text = "ERR"
                    tvStatus.setTextColor(ContextCompat.getColor(this@RemoteDesktopActivity, R.color.accent_red))
                }
                ConnectionState.DISCONNECTED -> {
                    tvStatus.text = "OFF"
                    tvStatus.setTextColor(ContextCompat.getColor(this@RemoteDesktopActivity, R.color.text_secondary))
                }
            }
        }

        override fun onFrame(bitmap: Bitmap) {
            remoteCanvas.updateFrame(bitmap)
        }

        override fun onLatencyUpdated(rttMs: Long) {
            tvStatus.text = "${rttMs}ms"
        }
    }

    override fun onDestroy() {
        clearStickyModifiers()
        client.disconnect()
        super.onDestroy()
    }

    companion object {
        const val EXTRA_HOST = "host"
        const val EXTRA_PORT = "port"
        const val EXTRA_TOKEN = "token"
        const val EXTRA_QUALITY = "quality"
    }
}
