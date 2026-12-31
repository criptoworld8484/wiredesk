package com.wiredesk.client.ui

/**
 * Leading+trailing edge coalescer for relative pointer movement events.
 * Sums deltas within each [intervalMs] window to avoid flooding the WebSocket
 * with 60-120+ small JSON messages per second while keeping cursor response snappy.
 */
class MotionCoalescer(
    private val scheduleFlush: (Long, Runnable) -> Unit,
    private val cancelFlush: (Runnable) -> Unit,
    private val onEmit: (Float, Float) -> Unit,
    private val intervalMs: Long = 16L,
) {
    private var accumX = 0f
    private var accumY = 0f
    private var lastEmitMs = -intervalMs
    private var pending = false

    private val flushRunnable = Runnable {
        pending = false
        emitAccumulated(lastEmitMs + intervalMs)
    }

    fun onEvent(dx: Float, dy: Float, nowMs: Long) {
        if (dx == 0f && dy == 0f) return
        accumX += dx
        accumY += dy
        val elapsed = nowMs - lastEmitMs
        if (elapsed >= intervalMs) {
            if (pending) {
                cancelFlush(flushRunnable)
                pending = false
            }
            emitAccumulated(nowMs)
        } else if (!pending) {
            pending = true
            val delay = (intervalMs - elapsed).coerceAtLeast(1L)
            scheduleFlush(delay, flushRunnable)
        }
    }

    fun flush(nowMs: Long) {
        if (pending) {
            cancelFlush(flushRunnable)
            pending = false
        }
        emitAccumulated(nowMs)
    }

    fun cancel() {
        if (pending) {
            cancelFlush(flushRunnable)
            pending = false
        }
        accumX = 0f
        accumY = 0f
    }

    private fun emitAccumulated(nowMs: Long) {
        val dx = accumX
        val dy = accumY
        accumX = 0f
        accumY = 0f
        if (dx != 0f || dy != 0f) {
            lastEmitMs = nowMs
            onEmit(dx, dy)
        }
    }
}

/**
 * Leading+trailing edge coalescer for absolute normalized pointer coordinates.
 * Always keeps only the latest (nx, ny) position within each [intervalMs] window.
 */
class AbsMotionCoalescer(
    private val scheduleFlush: (Long, Runnable) -> Unit,
    private val cancelFlush: (Runnable) -> Unit,
    private val onEmit: (Float, Float) -> Unit,
    private val intervalMs: Long = 16L,
) {
    private var hasPending = false
    private var pendingX = 0f
    private var pendingY = 0f
    private var lastEmitMs = -intervalMs
    private var scheduled = false

    private val flushRunnable = Runnable {
        scheduled = false
        emitPending(lastEmitMs + intervalMs)
    }

    fun onEvent(nx: Float, ny: Float, nowMs: Long) {
        pendingX = nx
        pendingY = ny
        hasPending = true
        val elapsed = nowMs - lastEmitMs
        if (elapsed >= intervalMs) {
            if (scheduled) {
                cancelFlush(flushRunnable)
                scheduled = false
            }
            emitPending(nowMs)
        } else if (!scheduled) {
            scheduled = true
            val delay = (intervalMs - elapsed).coerceAtLeast(1L)
            scheduleFlush(delay, flushRunnable)
        }
    }

    fun flush(nowMs: Long) {
        if (scheduled) {
            cancelFlush(flushRunnable)
            scheduled = false
        }
        emitPending(nowMs)
    }

    fun cancel() {
        if (scheduled) {
            cancelFlush(flushRunnable)
            scheduled = false
        }
        hasPending = false
    }

    private fun emitPending(nowMs: Long) {
        if (!hasPending) return
        val nx = pendingX
        val ny = pendingY
        hasPending = false
        lastEmitMs = nowMs
        onEmit(nx, ny)
    }
}
