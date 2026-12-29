package io.github.junhcha.weaver.launcher.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.Immutable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.lerp
import androidx.compose.ui.text.ExperimentalTextApi
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontVariation
import androidx.compose.ui.text.font.FontWeight
import io.github.junhcha.weaver.launcher.R

/** Paper, ink and one orange. Lines are ink hairlines; the calendar grid is the same line at 42%. */
@Immutable
data class Palette(
    val dark: Boolean,
    val paper: Color,
    val ink: Color,
    val muted: Color,
    val accent: Color = Color(0xFFF05A14),
    /** Text on the accent color, in both themes. */
    val onAccent: Color = Color(0xFF151515),
) {
    val gridLine: Color = ink.copy(alpha = 0.42f)
    val soft: Color = ink.copy(alpha = if (dark) 0.14f else 0.07f)
    val softSolid: Color = lerp(paper, ink, if (dark) 0.15f else 0.08f)
    /** Fill of an event bar in its calendar's [color], quiet enough for ink text on top. */
    fun tint(color: Color): Color = lerp(paper, color, if (dark) 0.42f else 0.3f)

    val capTop: Color = if (dark) Color(0xFF4C4C48) else Color(0xFFF8F6F1)
    val capBottom: Color = if (dark) Color(0xFF3A3A37) else Color(0xFFE5E2DA)
}

val LightPalette = Palette(dark = false, paper = Color(0xFFF4F2EC), ink = Color(0xFF151515), muted = Color(0xFF5F5D58))
val DarkPalette = Palette(dark = true, paper = Color(0xFF131312), ink = Color(0xFFEFEDE7), muted = Color(0xFFA3A19B))

val LocalPalette = staticCompositionLocalOf { LightPalette }

@OptIn(ExperimentalTextApi::class)
private fun grotesk(weight: Int) = Font(
    R.font.space_grotesk,
    FontWeight(weight),
    variationSettings = FontVariation.Settings(FontVariation.weight(weight)),
)

@OptIn(ExperimentalTextApi::class)
private fun inter(weight: Int) = Font(
    R.font.inter,
    FontWeight(weight),
    variationSettings = FontVariation.Settings(FontVariation.weight(weight)),
)

/** Numbers, the clock, month title and the switch tooltip. */
val Grotesk = FontFamily(grotesk(500), grotesk(700))

/** Everything else. */
val Inter = FontFamily(inter(400), inter(500), inter(700))

@Composable
fun WeaverTheme(content: @Composable () -> Unit) {
    CompositionLocalProvider(LocalPalette provides if (isSystemInDarkTheme()) DarkPalette else LightPalette, content = content)
}
