package com.wiredesk.client.ui

import org.junit.Assert.assertEquals
import org.junit.Test

class ViewportMathTest {

    @Test
    fun applyPinchZoom_clampsScaleAndResetsPanAtOne() {
        val zoomedOut = ViewportMath.applyPinchZoom(
            currentScale = 1.5f,
            scaleFactor = 0.2f,
            panX = -100f,
            panY = -50f,
            focusX = 400f,
            focusY = 300f,
        )
        assertEquals(1f, zoomedOut.scale, 1e-4f)
        assertEquals(0f, zoomedOut.panX, 1e-4f)
        assertEquals(0f, zoomedOut.panY, 1e-4f)

        val zoomedMax = ViewportMath.applyPinchZoom(
            currentScale = 4f,
            scaleFactor = 3f,
            panX = 0f,
            panY = 0f,
            focusX = 500f,
            focusY = 400f,
        )
        assertEquals(5f, zoomedMax.scale, 1e-4f)
    }

    @Test
    fun applyPinchZoom_keepsFocusPointStationary() {
        val basePointX = 320f
        val basePointY = 180f
        val currentScale = 1.5f
        val panX = -40f
        val panY = -20f
        val focusX = basePointX * currentScale + panX
        val focusY = basePointY * currentScale + panY

        val next = ViewportMath.applyPinchZoom(
            currentScale = currentScale,
            scaleFactor = 2f,
            panX = panX,
            panY = panY,
            focusX = focusX,
            focusY = focusY,
        )
        assertEquals(3f, next.scale, 1e-4f)
        assertEquals(focusX, basePointX * next.scale + next.panX, 1e-3f)
        assertEquals(focusY, basePointY * next.scale + next.panY, 1e-3f)
    }

    @Test
    fun clampPan_preventsLeavingDesktopEdges() {
        // 1000x800 viewport with full-bleed base rect [0, 1000] x [0, 800] at 2x zoom -> [0..2000] x [0..1600]
        val tooRight = ViewportMath.clampPan(
            panX = 200f,
            panY = 150f,
            scale = 2f,
            viewW = 1000f,
            viewH = 800f,
            baseLeft = 0f,
            baseTop = 0f,
            baseRight = 1000f,
            baseBottom = 800f,
        )
        assertEquals(0f, tooRight.x, 1e-4f)
        assertEquals(0f, tooRight.y, 1e-4f)

        val tooLeft = ViewportMath.clampPan(
            panX = -1500f,
            panY = -1200f,
            scale = 2f,
            viewW = 1000f,
            viewH = 800f,
            baseLeft = 0f,
            baseTop = 0f,
            baseRight = 1000f,
            baseBottom = 800f,
        )
        assertEquals(-1000f, tooLeft.x, 1e-4f)
        assertEquals(-800f, tooLeft.y, 1e-4f)
    }

    @Test
    fun clampPan_centersAxisSmallerThanViewport() {
        // Letterboxed 16:9 image inside 1000x1000 viewport: baseTop=200, baseBottom=800 (height=600)
        // At 1.5x zoom: scaled height = 900 <= 1000 -> centered at [50, 950]
        val clamped = ViewportMath.clampPan(
            panX = 0f,
            panY = 999f,
            scale = 1.5f,
            viewW = 1000f,
            viewH = 1000f,
            baseLeft = 0f,
            baseTop = 200f,
            baseRight = 1000f,
            baseBottom = 800f,
        )
        val scaledTop = 200f * 1.5f + clamped.y
        val scaledBottom = 800f * 1.5f + clamped.y
        assertEquals(50f, scaledTop, 1e-3f)
        assertEquals(950f, scaledBottom, 1e-3f)
    }
}
