package com.wiredesk.client

import com.wiredesk.client.ui.MotionCoalescer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class MotionCoalescerTest {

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
    fun emitsLeadingEdgeImmediatelyAndCoalescesTrailingWindow() {
        val scheduler = FakeScheduler()
        val emitted = mutableListOf<Pair<Float, Float>>()
        val coalescer = MotionCoalescer(
            scheduleFlush = scheduler::schedule,
            cancelFlush = scheduler::cancel,
            onEmit = { dx, dy -> emitted.add(dx to dy) },
            intervalMs = 16L,
        )

        coalescer.onEvent(3f, 4f, nowMs = 100L)
        assertEquals(listOf(3f to 4f), emitted)
        assertEquals(null, scheduler.nextRunnable)

        // Within 16ms window: deltas are summed and a single trailing flush is scheduled
        coalescer.onEvent(2f, 1f, nowMs = 104L)
        coalescer.onEvent(5f, -2f, nowMs = 108L)
        assertEquals(listOf(3f to 4f), emitted)
        assertEquals(12L, scheduler.lastDelayMs)

        scheduler.fire()
        assertEquals(listOf(3f to 4f, 7f to -1f), emitted)
    }

    @Test
    fun flushEmitsPendingImmediatelyAndCancelsTimer() {
        val scheduler = FakeScheduler()
        val emitted = mutableListOf<Pair<Float, Float>>()
        val coalescer = MotionCoalescer(
            scheduleFlush = scheduler::schedule,
            cancelFlush = scheduler::cancel,
            onEmit = { dx, dy -> emitted.add(dx to dy) },
            intervalMs = 16L,
        )

        coalescer.onEvent(1f, 0f, nowMs = 10L)
        coalescer.onEvent(4f, 5f, nowMs = 14L)
        coalescer.flush(nowMs = 15L)

        assertEquals(listOf(1f to 0f, 4f to 5f), emitted)
        assertEquals(null, scheduler.nextRunnable)
    }

    @Test
    fun cancelDropsPendingDeltaAndTimer() {
        val scheduler = FakeScheduler()
        val emitted = mutableListOf<Pair<Float, Float>>()
        val coalescer = MotionCoalescer(
            scheduleFlush = scheduler::schedule,
            cancelFlush = scheduler::cancel,
            onEmit = { dx, dy -> emitted.add(dx to dy) },
            intervalMs = 16L,
        )

        coalescer.onEvent(2f, 2f, nowMs = 10L)
        coalescer.onEvent(9f, 9f, nowMs = 12L)
        coalescer.cancel()
        assertEquals(null, scheduler.nextRunnable)
        coalescer.flush(nowMs = 20L)
        assertTrue(emitted.size == 1)
    }
}
