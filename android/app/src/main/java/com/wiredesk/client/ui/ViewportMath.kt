package com.wiredesk.client.ui

/**
 * Pure viewport zoom/pan math matching RemoteCanvasView's draw matrix:
 *   baseRect (ScaleToFit.CENTER) -> postScale(scale, scale) -> postTranslate(panX, panY)
 */
object ViewportMath {
    data class PanOffset(val x: Float, val y: Float)

    data class ZoomState(val scale: Float, val panX: Float, val panY: Float)

    fun applyPinchZoom(
        currentScale: Float,
        scaleFactor: Float,
        panX: Float,
        panY: Float,
        focusX: Float,
        focusY: Float,
        minScale: Float = 1f,
        maxScale: Float = 5f,
    ): ZoomState {
        val safeCurrent = currentScale.coerceAtLeast(minScale)
        val nextScale = (safeCurrent * scaleFactor).coerceIn(minScale, maxScale)
        if (nextScale <= minScale + 0.001f) {
            return ZoomState(scale = minScale, panX = 0f, panY = 0f)
        }
        val applied = nextScale / safeCurrent
        val nextPanX = (panX - focusX) * applied + focusX
        val nextPanY = (panY - focusY) * applied + focusY
        return ZoomState(scale = nextScale, panX = nextPanX, panY = nextPanY)
    }

    fun clampPan(
        panX: Float,
        panY: Float,
        scale: Float,
        viewW: Float,
        viewH: Float,
        baseLeft: Float,
        baseTop: Float,
        baseRight: Float,
        baseBottom: Float,
    ): PanOffset {
        if (scale <= 1.001f || viewW <= 0f || viewH <= 0f) {
            return PanOffset(0f, 0f)
        }
        val clampedX = clampAxis(panX, scale, viewW, baseLeft, baseRight)
        val clampedY = clampAxis(panY, scale, viewH, baseTop, baseBottom)
        return PanOffset(clampedX, clampedY)
    }

    private fun clampAxis(
        pan: Float,
        scale: Float,
        viewSize: Float,
        baseStart: Float,
        baseEnd: Float,
    ): Float {
        val scaledStart = baseStart * scale
        val scaledEnd = baseEnd * scale
        val scaledSize = scaledEnd - scaledStart
        return if (scaledSize <= viewSize) {
            val targetStart = (viewSize - scaledSize) / 2f
            targetStart - scaledStart
        } else {
            val minPan = viewSize - scaledEnd
            val maxPan = -scaledStart
            pan.coerceIn(minPan, maxPan)
        }
    }
}
