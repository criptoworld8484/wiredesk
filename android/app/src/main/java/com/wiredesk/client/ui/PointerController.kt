package com.wiredesk.client.ui

import kotlin.math.hypot

/**
 * Tracks a normalized local virtual cursor in [0..1] screen space with
 * density-independent movement and a gentle RustDesk-style speed curve:
 * slow nudges stay ultra-fine for small buttons and fields, while faster
 * swipes cover the desktop comfortably. Zooming in scales movement down
 * proportionally for pixel-exact aiming.
 */
class PointerController(
    initialX: Float = 0.5f,
    initialY: Float = 0.5f,
) {
    var cursorNx: Float = initialX.coerceIn(0f, 1f)
        private set
    var cursorNy: Float = initialY.coerceIn(0f, 1f)
        private set

    fun setNormalized(nx: Float, ny: Float): Pair<Float, Float> {
        cursorNx = nx.coerceIn(0f, 1f)
        cursorNy = ny.coerceIn(0f, 1f)
        return cursorNx to cursorNy
    }

    fun moveByPixels(
        dxPx: Float,
        dyPx: Float,
        density: Float,
        userScale: Float,
    ): Pair<Float, Float> {
        val safeDensity = density.coerceAtLeast(1f)
        val safeScale = userScale.coerceAtLeast(1f)
        val dxDp = dxPx / safeDensity
        val dyDp = dyPx / safeDensity
        val distDp = hypot(dxDp, dyDp)
        if (distDp == 0f) return cursorNx to cursorNy

        val gain = speedGain(distDp)
        val denom = REFERENCE_SPAN_DP * safeScale
        cursorNx = (cursorNx + (dxDp * gain) / denom).coerceIn(0f, 1f)
        cursorNy = (cursorNy + (dyDp * gain) / denom).coerceIn(0f, 1f)
        return cursorNx to cursorNy
    }

    companion object {
        private const val REFERENCE_SPAN_DP = 360f
        private const val FINE_DP = 2.5f
        private const val MEDIUM_DP = 14f
        private const val FAST_DP = 28f
        private const val FINE_GAIN = 0.65f
        private const val MEDIUM_GAIN = 1.45f
        private const val MAX_GAIN = 2.1f

        internal fun speedGain(distDp: Float): Float = when {
            distDp <= FINE_DP -> FINE_GAIN
            distDp <= MEDIUM_DP -> {
                val t = (distDp - FINE_DP) / (MEDIUM_DP - FINE_DP)
                FINE_GAIN + t * (MEDIUM_GAIN - FINE_GAIN)
            }
            else -> {
                val t = ((distDp - MEDIUM_DP) / (FAST_DP - MEDIUM_DP)).coerceIn(0f, 1f)
                MEDIUM_GAIN + t * (MAX_GAIN - MEDIUM_GAIN)
            }
        }
    }
}
