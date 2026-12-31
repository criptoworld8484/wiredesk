package com.wiredesk.client.ui

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.view.View
import android.view.ViewConfiguration
import kotlin.math.abs
import kotlin.math.hypot

/**
 * Displays the remote desktop stream with RealVNC-style pinch-to-zoom (up to 5x) and pan
 * in both modes:
 * - Touchpad mode: 1-finger drag moves cursor relatively, tap=left click, 2-finger pinch zooms,
 *   2-finger drag pans when zoomed (or scrolls vertically at 1x), 2-finger tap=right click,
 *   long-press+drag=left button drag.
 * - Direct touch mode: tap maps to normalized screen coordinates and clicks there,
 *   long-press=right click, 2-finger pinch/drag zooms and pans the viewport.
 */
class RemoteCanvasView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr) {

    enum class InputMode {
        TOUCHPAD,
        DIRECT,
    }

    interface InputListener {
        fun onMoveAbs(nx: Float, ny: Float)
        fun onMoveRel(dx: Float, dy: Float)
        fun onButton(button: String, down: Boolean)
        fun onScroll(dx: Int, dy: Int)
    }

    var inputListener: InputListener? = null
    var inputMode: InputMode = InputMode.TOUCHPAD
    var onZoomChanged: ((Float) -> Unit)? = null

    private enum class TwoFingerGesture {
        UNDECIDED,
        ZOOM_PAN,
        SCROLL,
    }

    private var frameBitmap: Bitmap? = null
    private val bitmapPaint = Paint(Paint.FILTER_BITMAP_FLAG)
    private val indicatorPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(180, 76, 141, 255)
        style = Paint.Style.STROKE
        strokeWidth = 4f
    }
    private val cursorFillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        style = Paint.Style.FILL
    }
    private val cursorStrokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(235, 18, 22, 28)
        style = Paint.Style.STROKE
        strokeWidth = 2f * resources.displayMetrics.density
        strokeJoin = Paint.Join.ROUND
    }
    private val cursorPath = Path()
    private val cursorPoint = FloatArray(2)
    private val pointerController = PointerController()

    private val baseMatrix = Matrix()
    private val drawMatrix = Matrix()
    private val inverseMatrix = Matrix()
    private val imageRect = RectF()
    private val viewRect = RectF()
    private val baseRect = RectF()

    private var userScale = 1f
    private var panX = 0f
    private var panY = 0f

    private val density = resources.displayMetrics.density.coerceAtLeast(1f)
    private val moveSlopPx = 4.5f * density
    private val touchSlop = ViewConfiguration.get(context).scaledTouchSlop
    private val longPressTimeout = ViewConfiguration.getLongPressTimeout().toLong()
    private val handler = Handler(Looper.getMainLooper())
    private val absCoalescer = AbsMotionCoalescer(
        scheduleFlush = { delayMs, runnable -> handler.postDelayed(runnable, delayMs) },
        cancelFlush = { runnable -> handler.removeCallbacks(runnable) },
        onEmit = { nx, ny -> inputListener?.onMoveAbs(nx, ny) },
        intervalMs = 16L,
    )

    private var downX = 0f
    private var downY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var initialTwoFingerX = 0f
    private var initialTwoFingerY = 0f
    private var initialTwoFingerSpan = 0f
    private var lastTwoFingerY = 0f
    private var lastTwoFingerX = 0f
    private var twoFingerGesture = TwoFingerGesture.UNDECIDED
    private var scrollAccumY = 0f
    private var movedBeyondSlop = false
    private var isDraggingLeft = false
    private var sawMultiTouch = false
    private var multiTouchMoved = false
    private var dragIndicatorActive = false

    private val scaleDetector = ScaleGestureDetector(
        context,
        object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
            override fun onScale(detector: ScaleGestureDetector): Boolean {
                if (twoFingerGesture == TwoFingerGesture.SCROLL) {
                    return false
                }
                val factor = detector.scaleFactor
                if (twoFingerGesture == TwoFingerGesture.UNDECIDED) {
                    if (abs(factor - 1f) <= 0.015f) {
                        return false
                    }
                    twoFingerGesture = TwoFingerGesture.ZOOM_PAN
                }
                val next = ViewportMath.applyPinchZoom(
                    currentScale = userScale,
                    scaleFactor = factor,
                    panX = panX,
                    panY = panY,
                    focusX = detector.focusX,
                    focusY = detector.focusY,
                    minScale = 1f,
                    maxScale = 5f,
                )
                userScale = next.scale
                panX = next.panX
                panY = next.panY
                clampCurrentPan()
                multiTouchMoved = true
                onZoomChanged?.invoke(userScale)
                invalidate()
                return true
            }
        },
    )

    private val longPressRunnable = Runnable {
        if (!movedBeyondSlop && !sawMultiTouch) {
            if (inputMode == InputMode.TOUCHPAD) {
                absCoalescer.flush(SystemClock.uptimeMillis())
                isDraggingLeft = true
                dragIndicatorActive = true
                inputListener?.onMoveAbs(pointerController.cursorNx, pointerController.cursorNy)
                inputListener?.onButton("left", true)
                performHapticFeedback(android.view.HapticFeedbackConstants.LONG_PRESS)
                invalidate()
            } else {
                absCoalescer.flush(SystemClock.uptimeMillis())
                mapToNormalized(downX, downY)?.let { (nx, ny) ->
                    pointerController.setNormalized(nx, ny)
                    inputListener?.onMoveAbs(nx, ny)
                    inputListener?.onButton("right", true)
                    inputListener?.onButton("right", false)
                    performHapticFeedback(android.view.HapticFeedbackConstants.LONG_PRESS)
                    invalidate()
                }
            }
        }
    }

    fun updateFrame(bitmap: Bitmap) {
        frameBitmap = bitmap
        invalidate()
    }

    fun resetZoom() {
        userScale = 1f
        panX = 0f
        panY = 0f
        onZoomChanged?.invoke(1f)
        invalidate()
    }

    private fun updateBaseRect(): Boolean {
        val bmp = frameBitmap ?: return false
        if (width <= 0 || height <= 0) return false
        imageRect.set(0f, 0f, bmp.width.toFloat(), bmp.height.toFloat())
        viewRect.set(0f, 0f, width.toFloat(), height.toFloat())
        baseMatrix.reset()
        baseMatrix.setRectToRect(imageRect, viewRect, Matrix.ScaleToFit.CENTER)
        baseMatrix.mapRect(baseRect, imageRect)
        return true
    }

    private fun clampCurrentPan() {
        if (!updateBaseRect()) return
        val clamped = ViewportMath.clampPan(
            panX = panX,
            panY = panY,
            scale = userScale,
            viewW = width.toFloat(),
            viewH = height.toFloat(),
            baseLeft = baseRect.left,
            baseTop = baseRect.top,
            baseRight = baseRect.right,
            baseBottom = baseRect.bottom,
        )
        panX = clamped.x
        panY = clamped.y
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        canvas.drawColor(Color.BLACK)

        val bmp = frameBitmap ?: return
        if (!updateBaseRect()) return

        clampCurrentPan()
        drawMatrix.set(baseMatrix)
        drawMatrix.postScale(userScale, userScale)
        drawMatrix.postTranslate(panX, panY)
        drawMatrix.invert(inverseMatrix)

        canvas.drawBitmap(bmp, drawMatrix, bitmapPaint)

        cursorPoint[0] = pointerController.cursorNx * bmp.width.toFloat()
        cursorPoint[1] = pointerController.cursorNy * bmp.height.toFloat()
        drawMatrix.mapPoints(cursorPoint)
        val cx = cursorPoint[0]
        val cy = cursorPoint[1]

        if (dragIndicatorActive) {
            canvas.drawCircle(cx, cy, 18f * density, indicatorPaint)
        }
        if (inputMode == InputMode.TOUCHPAD) {
            drawVirtualCursor(canvas, cx, cy)
        }
    }

    private fun drawVirtualCursor(canvas: Canvas, x: Float, y: Float) {
        val s = 10f * density
        cursorPath.reset()
        cursorPath.moveTo(x, y)
        cursorPath.lineTo(x, y + 1.65f * s)
        cursorPath.lineTo(x + 0.44f * s, y + 1.25f * s)
        cursorPath.lineTo(x + 0.74f * s, y + 1.85f * s)
        cursorPath.lineTo(x + 0.98f * s, y + 1.72f * s)
        cursorPath.lineTo(x + 0.68f * s, y + 1.13f * s)
        cursorPath.lineTo(x + 1.18f * s, y + 1.13f * s)
        cursorPath.close()
        canvas.drawPath(cursorPath, cursorFillPaint)
        canvas.drawPath(cursorPath, cursorStrokePaint)
    }

    private fun mapToNormalized(vx: Float, vy: Float): Pair<Float, Float>? {
        val bmp = frameBitmap ?: return null
        val pt = floatArrayOf(vx, vy)
        inverseMatrix.mapPoints(pt)
        val nx = (pt[0] / bmp.width.toFloat()).coerceIn(0f, 1f)
        val ny = (pt[1] / bmp.height.toFloat()).coerceIn(0f, 1f)
        return nx to ny
    }

    private fun twoFingerSpan(event: MotionEvent): Float =
        hypot(event.getX(1) - event.getX(0), event.getY(1) - event.getY(0))

    override fun onTouchEvent(event: MotionEvent): Boolean {
        scaleDetector.onTouchEvent(event)

        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                downX = event.x
                downY = event.y
                lastX = event.x
                lastY = event.y
                movedBeyondSlop = false
                sawMultiTouch = false
                multiTouchMoved = false
                twoFingerGesture = TwoFingerGesture.UNDECIDED
                isDraggingLeft = false
                scrollAccumY = 0f
                handler.postDelayed(longPressRunnable, longPressTimeout)
                return true
            }

            MotionEvent.ACTION_POINTER_DOWN -> {
                handler.removeCallbacks(longPressRunnable)
                sawMultiTouch = true
                if (event.pointerCount == 2) {
                    initialTwoFingerX = (event.getX(0) + event.getX(1)) / 2f
                    initialTwoFingerY = (event.getY(0) + event.getY(1)) / 2f
                    initialTwoFingerSpan = twoFingerSpan(event)
                    lastTwoFingerX = initialTwoFingerX
                    lastTwoFingerY = initialTwoFingerY
                    twoFingerGesture = TwoFingerGesture.UNDECIDED
                }
                return true
            }

            MotionEvent.ACTION_MOVE -> {
                if (event.pointerCount >= 2) {
                    val cx = (event.getX(0) + event.getX(1)) / 2f
                    val cy = (event.getY(0) + event.getY(1)) / 2f
                    val dx = cx - lastTwoFingerX
                    val dy = cy - lastTwoFingerY
                    val spanDelta = abs(twoFingerSpan(event) - initialTwoFingerSpan)

                    if (twoFingerGesture == TwoFingerGesture.UNDECIDED) {
                        if (spanDelta > 24f || (scaleDetector.isInProgress && abs(scaleDetector.scaleFactor - 1f) > 0.015f)) {
                            twoFingerGesture = TwoFingerGesture.ZOOM_PAN
                        } else if (hypot(cx - initialTwoFingerX, cy - initialTwoFingerY) > touchSlop) {
                            twoFingerGesture =
                                if (userScale > 1.01f || inputMode == InputMode.DIRECT) {
                                    TwoFingerGesture.ZOOM_PAN
                                } else {
                                    TwoFingerGesture.SCROLL
                                }
                        }
                    }

                    if (hypot(dx, dy) > 4f || spanDelta > 24f) {
                        multiTouchMoved = true
                    }

                    when (twoFingerGesture) {
                        TwoFingerGesture.ZOOM_PAN -> {
                            if (userScale > 1.01f) {
                                panX += dx
                                panY += dy
                                clampCurrentPan()
                                invalidate()
                            }
                        }
                        TwoFingerGesture.SCROLL -> {
                            scrollAccumY += dy
                            val stepPx = 36f
                            val steps = (scrollAccumY / stepPx).toInt()
                            if (steps != 0) {
                                scrollAccumY -= steps * stepPx
                                absCoalescer.flush(SystemClock.uptimeMillis())
                                inputListener?.onScroll(0, steps)
                            }
                        }
                        TwoFingerGesture.UNDECIDED -> Unit
                    }

                    lastTwoFingerX = cx
                    lastTwoFingerY = cy
                    return true
                }

                if (sawMultiTouch) return true

                val justCrossedSlop = !movedBeyondSlop && hypot(event.x - downX, event.y - downY) > moveSlopPx
                if (justCrossedSlop) {
                    movedBeyondSlop = true
                    if (!isDraggingLeft) {
                        handler.removeCallbacks(longPressRunnable)
                    }
                }
                val dx = if (justCrossedSlop && !isDraggingLeft) event.x - downX else event.x - lastX
                val dy = if (justCrossedSlop && !isDraggingLeft) event.y - downY else event.y - lastY
                if (movedBeyondSlop || isDraggingLeft) {
                    val now = SystemClock.uptimeMillis()
                    if (inputMode == InputMode.TOUCHPAD) {
                        val (nx, ny) = pointerController.moveByPixels(dx, dy, density, userScale)
                        absCoalescer.onEvent(nx, ny, now)
                        invalidate()
                    } else {
                        mapToNormalized(event.x, event.y)?.let { (nx, ny) ->
                            pointerController.setNormalized(nx, ny)
                            absCoalescer.onEvent(nx, ny, now)
                            invalidate()
                        }
                    }
                }
                lastX = event.x
                lastY = event.y
                return true
            }

            MotionEvent.ACTION_POINTER_UP -> {
                if (event.pointerCount == 2 && !multiTouchMoved && inputMode == InputMode.TOUCHPAD) {
                    absCoalescer.flush(SystemClock.uptimeMillis())
                    inputListener?.onMoveAbs(pointerController.cursorNx, pointerController.cursorNy)
                    inputListener?.onButton("right", true)
                    inputListener?.onButton("right", false)
                    multiTouchMoved = true
                }
                return true
            }

            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                handler.removeCallbacks(longPressRunnable)
                absCoalescer.flush(SystemClock.uptimeMillis())
                twoFingerGesture = TwoFingerGesture.UNDECIDED
                if (isDraggingLeft) {
                    isDraggingLeft = false
                    dragIndicatorActive = false
                    inputListener?.onButton("left", false)
                    invalidate()
                } else if (!sawMultiTouch && !movedBeyondSlop && event.actionMasked == MotionEvent.ACTION_UP) {
                    if (inputMode == InputMode.TOUCHPAD) {
                        inputListener?.onMoveAbs(pointerController.cursorNx, pointerController.cursorNy)
                        inputListener?.onButton("left", true)
                        inputListener?.onButton("left", false)
                    } else {
                        mapToNormalized(event.x, event.y)?.let { (nx, ny) ->
                            pointerController.setNormalized(nx, ny)
                            inputListener?.onMoveAbs(nx, ny)
                            inputListener?.onButton("left", true)
                            inputListener?.onButton("left", false)
                            invalidate()
                        }
                    }
                }
                sawMultiTouch = false
                return true
            }
        }
        return super.onTouchEvent(event)
    }

    override fun onDetachedFromWindow() {
        absCoalescer.cancel()
        handler.removeCallbacks(longPressRunnable)
        super.onDetachedFromWindow()
    }
}
