package com.wiredesk.client.model

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

enum class QualityPreset(
    val fps: Int,
    val quality: Int,
    val maxWidth: Int,
) {
    LOW(fps = 12, quality = 55, maxWidth = 720),
    BALANCED(fps = 20, quality = 70, maxWidth = 1280),
    HIGH(fps = 25, quality = 85, maxWidth = 1920),
    ;

    companion object {
        fun fromName(name: String?): QualityPreset =
            entries.firstOrNull { it.name == name } ?: BALANCED
    }
}

data class HostProfile(
    val id: String = UUID.randomUUID().toString(),
    val name: String,
    val host: String,
    val port: Int = 5909,
    val token: String,
    val qualityPreset: QualityPreset = QualityPreset.BALANCED,
) {
    fun toJson(): JSONObject =
        JSONObject()
            .put("id", id)
            .put("name", name)
            .put("host", host)
            .put("port", port)
            .put("token", token)
            .put("qualityPreset", qualityPreset.name)

    companion object {
        fun fromJson(obj: JSONObject): HostProfile =
            HostProfile(
                id = obj.optString("id", UUID.randomUUID().toString()),
                name = obj.optString("name", obj.optString("host")),
                host = obj.getString("host"),
                port = obj.optInt("port", 5909),
                token = obj.getString("token"),
                qualityPreset = QualityPreset.fromName(obj.optString("qualityPreset")),
            )
    }
}

class ProfileStore(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun loadAll(): List<HostProfile> {
        val raw = prefs.getString(KEY_PROFILES, null) ?: return emptyList()
        return try {
            val arr = JSONArray(raw)
            buildList {
                for (i in 0 until arr.length()) {
                    add(HostProfile.fromJson(arr.getJSONObject(i)))
                }
            }
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun upsert(profile: HostProfile) {
        val list = loadAll().toMutableList()
        val idx = list.indexOfFirst {
            it.id == profile.id || (it.host == profile.host && it.port == profile.port)
        }
        if (idx >= 0) {
            list[idx] = profile
        } else {
            list.add(0, profile)
        }
        persist(list)
    }

    fun delete(profileId: String) {
        persist(loadAll().filterNot { it.id == profileId })
    }

    private fun persist(list: List<HostProfile>) {
        val arr = JSONArray()
        list.forEach { arr.put(it.toJson()) }
        prefs.edit().putString(KEY_PROFILES, arr.toString()).apply()
    }

    companion object {
        private const val PREFS_NAME = "wiredesk_profiles"
        private const val KEY_PROFILES = "profiles"
    }
}
