package com.wiredesk.client.ui

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.RectF
import android.os.Handler
import android.os.Looper
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.view.View
import android.view.ViewConfiguration
import kotlin.math.hypot

/**
 * Displays the remote desktop stream with pinch-to-zoom and supports two input modes:
 * - Touchpad mode: 1-finger drag moves cursor relatively, tap=left click, 2-finger tap=right click,
 *   2-finger vertical drag=scroll, long-press+drag=left button drag.
 * - Direct touch mode: tap maps to normalized screen coordinates and clicks there, long-press=right click,
 *   2-finger pinch/pan zooms and pans the viewport.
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

    private var frameBitmap: Bitmap? = null
    private val bitmapPaint = Paint(Paint.FILTER_BITMAP_FLAG)
    private val indicatorPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(180, 76, 141, 255)
        style = Paint.Style.STROKE
        strokeWidth = 4f
    }

    private val drawMatrix = Matrix()
    private val inverseMatrix = Matrix()
    private val imageRect = RectF()
    private val viewRect = RectF()

    private var userScale = 1f
    private var panX = 0f
    private var panY = 0f

    private val touchSlop = ViewConfiguration.get(context).scaledTouchSlop
    private val longPressTimeout = ViewConfiguration.getLongPressTimeout().toLong()
    private val handler = Handler(Looper.getMainLooper())

    private var downX = 0f
    private var downY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var lastTwoFingerY = 0f
    private var lastTwoFingerX = 0f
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
                val factor = detector.scaleFactor
                val next = (userScale * factor).coerceIn(1f, 4f)
                val applied = next / userScale
                userScale = next
                panX = (panX - detector.focusX) * applied + detector.focusX
                panY = (panY - detector.focusY) * applied + detector.focusY
                if (userScale == 1f) {
                    panX = 0f
                    panY = 0f
                }
                multiTouchMoved = true
                invalidate()
                return true
            }
        },
    )

    private val longPressRunnable = Runnable {
        if (!movedBeyondSlop && !sawMultiTouch) {
            if (inputMode == InputMode.TOUCHPAD) {
                isDraggingLeft = true
                dragIndicatorActive = true
                inputListener?.onButton("left", true)
                performHapticFeedback(android.view.HapticFeedbackConstants.LONG_PRESS)
                invalidate()
            } else {
                mapToNormalized(downX, downY)?.let { (nx, ny) ->
                    inputListener?.onMoveAbs(nx, ny)
                    inputListener?.onButton("right", true)
                    inputListener?.onButton("right", false)
                    performHapticFeedback(android.view.HapticFeedbackConstants.LONG_PRESS)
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
        invalidate()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        canvas.drawColor(Color.BLACK)

        val bmp = frameBitmap ?: return
        imageRect.set(0f, 0f, bmp.width.toFloat(), bmp.height.toFloat())
        viewRect.set(0f, 0f, width.toFloat(), height.toFloat())

        drawMatrix.reset()
        drawMatrix.setRectToRect(imageRect, viewRect, Matrix.ScaleToFit.CENTER)
        drawMatrix.postScale(userScale, userScale)
        drawMatrix.postTranslate(panX, panY)
        drawMatrix.invert(inverseMatrix)

        canvas.drawBitmap(bmp, drawMatrix, bitmapPaint)

        if (dragIndicatorActive) {
            canvas.drawCircle(lastX, lastY, 32f, indicatorPaint)
        }
    }

    private fun mapToNormalized(vx: Float, vy: Float): Pair<Float, Float>? {
        val bmp = frameBitmap ?: return null
        val pt = floatArrayOf(vx, vy)
        inverseMatrix.mapPoints(pt)
        val nx = (pt[0] / bmp.width.toFloat()).coerceIn(0f, 1f)
        val ny = (pt[1] / bmp.height.toFloat()).coerceIn(0f, 1f)
        return nx to ny
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (inputMode == InputMode.DIRECT) {
            scaleDetector.onTouchEvent(event)
        }

        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                downX = event.x
                downY = event.y
                lastX = event.x
                lastY = event.y
                movedBeyondSlop = false
                sawMultiTouch = false
                multiTouchMoved = false
                isDraggingLeft = false
                scrollAccumY = 0f
                handler.postDelayed(longPressRunnable, longPressTimeout)
                return true
            }

            MotionEvent.ACTION_POINTER_DOWN -> {
                handler.removeCallbacks(longPressRunnable)
                sawMultiTouch = true
                if (event.pointerCount == 2) {
                    lastTwoFingerX = (event.getX(0) + event.getX(1)) / 2f
                    lastTwoFingerY = (event.getY(0) + event.getY(1)) / 2f
                }
                return true
            }

            MotionEvent.ACTION_MOVE -> {
                if (event.pointerCount >= 2) {
                    val cx = (event.getX(0) + event.getX(1)) / 2f
                    val cy = (event.getY(0) + event.getY(1)) / 2f
                    val dx = cx - lastTwoFingerX
                    val dy = cy - lastTwoFingerY
                    if (hypot(dx, dy) > 4f) {
                        multiTouchMoved = true
                    }
                    if (inputMode == InputMode.TOUCHPAD) {
                        scrollAccumY += dy
                        val stepPx = 36f
                        val steps = (scrollAccumY / stepPx).toInt()
                        if (steps != 0) {
                            scrollAccumY -= steps * stepPx
                            inputListener?.onScroll(0, steps)
                        }
                    } else if (userScale > 1f) {
                        panX += dx
                        panY += dy
                        invalidate()
                    }
                    lastTwoFingerX = cx
                    lastTwoFingerY = cy
                    return true
                }

                if (sawMultiTouch) return true

                val dx = event.x - lastX
                val dy = event.y - lastY
                if (!movedBeyondSlop && hypot(event.x - downX, event.y - downY) > touchSlop) {
                    movedBeyondSlop = true
                    if (!isDraggingLeft) {
                        handler.removeCallbacks(longPressRunnable)
                    }
                }
                if (inputMode == InputMode.TOUCHPAD && (movedBeyondSlop || isDraggingLeft)) {
                    inputListener?.onMoveRel(dx * 1.4f, dy * 1.4f)
                    if (dragIndicatorActive) {
                        invalidate()
                    }
                }
                lastX = event.x
                lastY = event.y
                return true
            }

            MotionEvent.ACTION_POINTER_UP -> {
                if (event.pointerCount == 2 && !multiTouchMoved && inputMode == InputMode.TOUCHPAD) {
                    inputListener?.onButton("right", true)
                    inputListener?.onButton("right", false)
                    multiTouchMoved = true
                }
                return true
            }

            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                handler.removeCallbacks(longPressRunnable)
                if (isDraggingLeft) {
                    isDraggingLeft = false
                    dragIndicatorActive = false
                    inputListener?.onButton("left", false)
                    invalidate()
                } else if (!sawMultiTouch && !movedBeyondSlop && event.actionMasked == MotionEvent.ACTION_UP) {
                    if (inputMode == InputMode.TOUCHPAD) {
                        inputListener?.onButton("left", true)
                        inputListener?.onButton("left", false)
                    } else {
                        mapToNormalized(event.x, event.y)?.let { (nx, ny) ->
                            inputListener?.onMoveAbs(nx, ny)
                            inputListener?.onButton("left", true)
                            inputListener?.onButton("left", false)
                        }
                    }
                }
                sawMultiTouch = false
                return true
            }
        }
        return super.onTouchEvent(event)
    }
}
