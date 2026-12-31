package com.wiredesk.client

import com.wiredesk.client.ui.AbsMotionCoalescer
import com.wiredesk.client.ui.PointerController
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class PointerControllerTest {

    private class FakeScheduler {
        var nextRunnable: Runnable? = null
        var lastDelayMs: Long = -1L

        fun schedule(delayMs: Long, runnable: Runnable) {
            lastDelayMs = delayMs
            nextRunnable = runnable
        }

        fun cancel(runnable: Runnable) {
            if (nextRunnable === runnable) {
                nextRunnable = null
            }
        }

        fun fire() {
            val r = nextRunnable
            nextRunnable = null
            r?.run()
        }
    }

    @Test
    fun densityNormalizationMatchesAcrossScreens() {
        val mdpi = PointerController(0.5f, 0.5f)
        val xxhdpi = PointerController(0.5f, 0.5f)

        val (x1, y1) = mdpi.moveByPixels(dxPx = 10f, dyPx = 0f, density = 1f, userScale = 1f)
        val (x2, y2) = xxhdpi.moveByPixels(dxPx = 30f, dyPx = 0f, density = 3f, userScale = 1f)

        assertEquals(x1, x2, 1e-5f)
        assertEquals(y1, y2, 1e-5f)
    }

    @Test
    fun speedCurveMakesFastSwipesFasterThanFineNudges() {
        val fine = PointerController(0f, 0f)
        val fast = PointerController(0f, 0f)

        // Same total 20dp moved as 10 tiny 2dp steps vs 1 fast 20dp swipe
        repeat(10) {
            fine.moveByPixels(dxPx = 2f, dyPx = 0f, density = 1f, userScale = 1f)
        }
        fast.moveByPixels(dxPx = 20f, dyPx = 0f, density = 1f, userScale = 1f)

        assertTrue(fast.cursorNx > fine.cursorNx * 2f)
    }

    @Test
    fun zoomScalesMovementProportionally() {
        val normal = PointerController(0.5f, 0.5f)
        val zoomed = PointerController(0.5f, 0.5f)

        normal.moveByPixels(dxPx = 12f, dyPx = 6f, density = 1f, userScale = 1f)
        zoomed.moveByPixels(dxPx = 12f, dyPx = 6f, density = 1f, userScale = 3f)

        val dxNormal = normal.cursorNx - 0.5f
        val dxZoomed = zoomed.cursorNx - 0.5f
        assertEquals(dxNormal / 3f, dxZoomed, 1e-5f)
    }

    @Test
    fun clampsNormalizedCursorToUnitSquare() {
        val pc = PointerController(0.9f, 0.1f)
        pc.moveByPixels(dxPx = 2000f, dyPx = -2000f, density = 1f, userScale = 1f)
        assertEquals(1f, pc.cursorNx, 1e-6f)
        assertEquals(0f, pc.cursorNy, 1e-6f)
    }

    @Test
    fun absMotionCoalescerKeepsOnlyLatestPositionWithinWindow() {
        val scheduler = FakeScheduler()
        val emitted = mutableListOf<Pair<Float, Float>>()
        val coalescer = AbsMotionCoalescer(
            scheduleFlush = scheduler::schedule,
            cancelFlush = scheduler::cancel,
            onEmit = { nx, ny -> emitted.add(nx to ny) },
            intervalMs = 16L,
        )

        coalescer.onEvent(0.1f, 0.2f, nowMs = 100L)
        assertEquals(listOf(0.1f to 0.2f), emitted)

        coalescer.onEvent(0.3f, 0.4f, nowMs = 104L)
        coalescer.onEvent(0.8f, 0.9f, nowMs = 108L)
        assertEquals(listOf(0.1f to 0.2f), emitted)
        assertEquals(12L, scheduler.lastDelayMs)

        scheduler.fire()
        assertEquals(listOf(0.1f to 0.2f, 0.8f to 0.9f), emitted)

        coalescer.onEvent(0.5f, 0.5f, nowMs = 120L)
        coalescer.flush(nowMs = 121L)
        assertEquals(listOf(0.1f to 0.2f, 0.8f to 0.9f, 0.5f to 0.5f), emitted)

        coalescer.onEvent(0.2f, 0.2f, nowMs = 125L)
        coalescer.cancel()
        coalescer.flush(nowMs = 140L)
        assertEquals(3, emitted.size)
    }
}
