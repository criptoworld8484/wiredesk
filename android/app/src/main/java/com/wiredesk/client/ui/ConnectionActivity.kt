package com.wiredesk.client.ui

import android.content.Intent
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.widget.ArrayAdapter
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import com.google.android.material.button.MaterialButton
import com.google.android.material.textfield.TextInputEditText
import com.wiredesk.client.R
import com.wiredesk.client.model.HostProfile
import com.wiredesk.client.model.ProfileStore
import com.wiredesk.client.model.QualityPreset

class ConnectionActivity : AppCompatActivity() {

    private lateinit var store: ProfileStore
    private lateinit var inputName: TextInputEditText
    private lateinit var inputHost: TextInputEditText
    private lateinit var inputPort: TextInputEditText
    private lateinit var inputToken: TextInputEditText
    private lateinit var spinnerQuality: Spinner
    private lateinit var profilesContainer: LinearLayout
    private lateinit var tvEmptyProfiles: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_connection)

        store = ProfileStore(this)
        inputName = findViewById(R.id.inputName)
        inputHost = findViewById(R.id.inputHost)
        inputPort = findViewById(R.id.inputPort)
        inputToken = findViewById(R.id.inputToken)
        spinnerQuality = findViewById(R.id.spinnerQuality)
        profilesContainer = findViewById(R.id.profilesContainer)
        tvEmptyProfiles = findViewById(R.id.tvEmptyProfiles)

        val qualityLabels = listOf(
            getString(R.string.quality_low),
            getString(R.string.quality_balanced),
            getString(R.string.quality_high),
        )
        spinnerQuality.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            qualityLabels,
        )
        spinnerQuality.setSelection(1) // Balanced default

        findViewById<MaterialButton>(R.id.btnSave).setOnClickListener {
            val profile = readFormProfile() ?: return@setOnClickListener
            store.upsert(profile)
            renderProfiles()
            Toast.makeText(this, "Saved ${profile.name}", Toast.LENGTH_SHORT).show()
        }

        findViewById<MaterialButton>(R.id.btnConnect).setOnClickListener {
            val profile = readFormProfile() ?: return@setOnClickListener
            store.upsert(profile)
            launchRemote(profile)
        }

        renderProfiles()
    }

    override fun onResume() {
        super.onResume()
        renderProfiles()
    }

    private fun readFormProfile(): HostProfile? {
        val host = inputHost.text?.toString()?.trim().orEmpty()
        if (host.isEmpty()) {
            inputHost.error = getString(R.string.error_empty_host)
            return null
        }

        val port = inputPort.text?.toString()?.trim()?.toIntOrNull()
        if (port == null || port !in 1..65535) {
            inputPort.error = getString(R.string.error_invalid_port)
            return null
        }

        val token = inputToken.text?.toString()?.trim().orEmpty()
        if (token.isEmpty()) {
            inputToken.error = getString(R.string.error_empty_token)
            return null
        }

        val name = inputName.text?.toString()?.trim().orEmpty().ifEmpty { host }
        val preset = when (spinnerQuality.selectedItemPosition) {
            0 -> QualityPreset.LOW
            2 -> QualityPreset.HIGH
            else -> QualityPreset.BALANCED
        }

        return HostProfile(
            name = name,
            host = host,
            port = port,
            token = token,
            qualityPreset = preset,
        )
    }

    private fun fillForm(profile: HostProfile) {
        inputName.setText(profile.name)
        inputHost.setText(profile.host)
        inputPort.setText(profile.port.toString())
        inputToken.setText(profile.token)
        spinnerQuality.setSelection(
            when (profile.qualityPreset) {
                QualityPreset.LOW -> 0
                QualityPreset.BALANCED -> 1
                QualityPreset.HIGH -> 2
            },
        )
    }

    private fun renderProfiles() {
        val profiles = store.loadAll()
        profilesContainer.removeAllViews()
        tvEmptyProfiles.visibility = if (profiles.isEmpty()) View.VISIBLE else View.GONE

        val inflater = LayoutInflater.from(this)
        for (profile in profiles) {
            val card = inflater.inflate(R.layout.item_host_profile, profilesContainer, false)
            card.findViewById<TextView>(R.id.tvProfileName).text = profile.name
            card.findViewById<TextView>(R.id.tvProfileEndpoint).text =
                "${profile.host}:${profile.port} · ${profile.qualityPreset.name.lowercase()}"

            card.setOnClickListener { fillForm(profile) }
            card.findViewById<MaterialButton>(R.id.btnProfileConnect).setOnClickListener {
                launchRemote(profile)
            }
            card.findViewById<MaterialButton>(R.id.btnProfileDelete).setOnClickListener {
                store.delete(profile.id)
                renderProfiles()
            }
            profilesContainer.addView(card)
        }
    }

    private fun launchRemote(profile: HostProfile) {
        val intent = Intent(this, RemoteDesktopActivity::class.java).apply {
            putExtra(RemoteDesktopActivity.EXTRA_HOST, profile.host)
            putExtra(RemoteDesktopActivity.EXTRA_PORT, profile.port)
            putExtra(RemoteDesktopActivity.EXTRA_TOKEN, profile.token)
            putExtra(RemoteDesktopActivity.EXTRA_QUALITY, profile.qualityPreset.name)
        }
        startActivity(intent)
    }
}
