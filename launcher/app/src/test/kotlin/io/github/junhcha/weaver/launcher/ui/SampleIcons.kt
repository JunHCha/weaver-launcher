package io.github.junhcha.weaver.launcher.ui

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path

/** Icons for the made-up apps, each a plain sign on a colored square: no one's real icon. */
internal fun sampleIcon(label: String, size: Int): Bitmap {
    val bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
    val canvas = Canvas(bitmap)
    canvas.scale(size / 96f, size / 96f)
    val fill = Paint(Paint.ANTI_ALIAS_FLAG)
    val pen = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeWidth = 8f; strokeCap = Paint.Cap.ROUND }
    fun ground(color: String) = canvas.drawColor(Color.parseColor(color))
    fun ink(color: String) = Color.parseColor(color).also { fill.color = it; pen.color = it }
    when (label) {
        "KakaoTalk", "Chat" -> {
            ground("#FFE100"); ink("#38201C")
            canvas.drawOval(17f, 21f, 79f, 69f, fill)
            canvas.drawPath(Path().apply { moveTo(30f, 60f); lineTo(27f, 82f); lineTo(50f, 66f); close() }, fill)
        }
        "Gmail", "Mail" -> {
            ground("#FFFFFF"); ink("#2F6FE4")
            canvas.drawRoundRect(16f, 26f, 80f, 72f, 8f, 8f, fill)
            ink("#FFFFFF")
            canvas.drawPath(Path().apply { moveTo(20f, 32f); lineTo(48f, 52f); lineTo(76f, 32f) }, pen.apply { strokeWidth = 6f })
        }
        "Messages" -> {
            ground("#2F7BF6"); ink("#FFFFFF")
            canvas.drawRoundRect(18f, 24f, 78f, 66f, 18f, 18f, fill)
            canvas.drawPath(Path().apply { moveTo(34f, 60f); lineTo(34f, 80f); lineTo(54f, 64f); close() }, fill)
            ink("#2F7BF6")
            for (x in listOf(34f, 48f, 62f)) canvas.drawCircle(x, 45f, 4.2f, fill)
        }
        "Phone" -> {
            ground("#2FBA58"); ink("#FFFFFF")
            canvas.drawArc(26f, -6f, 102f, 70f, 100f, 80f, false, pen.apply { strokeWidth = 13f; strokeCap = Paint.Cap.BUTT })
            canvas.save(); canvas.rotate(10f, 28f, 32f); canvas.drawRoundRect(18f, 22f, 38f, 42f, 5f, 5f, fill); canvas.restore()
            canvas.save(); canvas.rotate(-10f, 60f, 68f); canvas.drawRoundRect(52f, 58f, 72f, 78f, 5f, 5f, fill); canvas.restore()
        }
        "Notion", "Notes" -> {
            ground("#4B2A6B"); ink("#FFFFFF")
            for (y in listOf(30f, 48f, 66f)) canvas.drawLine(26f, y, if (y == 66f) 54f else 70f, y, pen)
        }
        else -> {
            ground("#E0607A"); ink("#FFFFFF")
            canvas.drawRoundRect(22f, 24f, 74f, 72f, 8f, 8f, pen.apply { strokeWidth = 7f })
            canvas.drawPath(Path().apply { moveTo(26f, 70f); lineTo(44f, 46f); lineTo(56f, 60f); lineTo(62f, 54f); lineTo(72f, 70f); close() }, fill)
        }
    }
    return bitmap
}
