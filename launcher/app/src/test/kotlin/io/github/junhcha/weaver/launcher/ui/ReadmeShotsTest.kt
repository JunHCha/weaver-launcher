package io.github.junhcha.weaver.launcher.ui

import android.app.Application
import android.content.ComponentName
import androidx.activity.ComponentActivity
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performTouchInput
import androidx.test.core.app.ApplicationProvider
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.data.Store
import io.github.junhcha.weaver.launcher.pods.PodCharge
import io.github.junhcha.weaver.launcher.pods.PodsBattery
import io.github.junhcha.weaver.launcher.theme.WeaverTheme
import java.time.Duration
import java.time.LocalDate
import java.time.LocalTime
import java.time.YearMonth
import java.time.ZoneOffset
import java.util.SimpleTimeZone
import java.util.TimeZone
import kotlin.math.abs
import org.junit.After
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestWatcher
import org.junit.runner.Description
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

private const val COVER = "w475dp-h694dp-420dpi"
private const val COVER_DARK = "w475dp-h694dp-night-420dpi"
private const val UNFOLDED = "w933dp-h659dp-land-420dpi"
private const val UNFOLDED_DARK = "w933dp-h659dp-land-night-420dpi"
private const val UPRIGHT = "w704dp-h888dp-port-420dpi"
private const val DESK = "w711dp-h430dp-land-420dpi"

/**
 * The screens pictured in the README, at the sizes of a Galaxy Z Fold8 less its bars and camera cutout, and with made-up apps and events, so a picture never
 * shows anyone's real calendar. `launcher/images/mockup.js` sets them into drawn phones.
 */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [36], qualifiers = COVER)
class ReadmeShotsTest {
    @get:Rule(order = 0)
    val registerActivity = object : TestWatcher() {
        override fun starting(description: Description) {
            val context = ApplicationProvider.getApplicationContext<Application>()
            shadowOf(context.packageManager).addActivityIfNotPresent(ComponentName(context.packageName, ComponentActivity::class.java.name))
        }
    }

    @get:Rule(order = 1)
    val compose = createAndroidComposeRule<ComponentActivity>()

    private val zone: TimeZone = TimeZone.getDefault()
    private val apps = FakeApps()
    private val calendar = FakeCalendar()
    private val pods = FakePods()
    private lateinit var vm: LauncherViewModel

    /** Moves the time zone, seconds included, to where it is just past 10:09, which is how clocks are pictured and what the drawn status bar says. */
    @Before
    fun tenPastTen() {
        val seconds = Duration.between(LocalTime.now(ZoneOffset.UTC), LocalTime.of(10, 9, 12)).seconds.toInt()
        val id = "GMT%s%02d:%02d:%02d".format(if (seconds < 0) "-" else "+", abs(seconds) / 3600, abs(seconds) / 60 % 60, abs(seconds) % 60)
        TimeZone.setDefault(SimpleTimeZone(seconds * 1000, id))
    }

    @After
    fun backToLocalTime() = TimeZone.setDefault(zone)

    private fun show(battery: PodsBattery? = PodsBattery(PodCharge(90, false), PodCharge(80, false), PodCharge(60, false))) {
        val today = LocalDate.now()
        fill(YearMonth.from(today))
        val context = ApplicationProvider.getApplicationContext<Application>()
        vm = LauncherViewModel(context, apps, calendar, pods, Store(context)) { today }
        compose.setContent { WeaverTheme { Home(vm, onSetAsHome = {}) } }
        val deadline = System.currentTimeMillis() + 5_000
        while (vm.apps.isEmpty() || vm.dock.pinned.isEmpty() || vm.calendars.isEmpty()) {
            check(System.currentTimeMillis() < deadline) { "the screen did not fill within 5 s" }
            Thread.sleep(10)
            compose.waitForIdle()
        }
        listOf("Maps", "Notes", "YouTube").forEach { label -> vm.launch(vm.apps.first { it.label == label }) }
        vm.onShown()
        pods.report(battery)
        compose.mainClock.advanceTimeBy(4_000)
        compose.waitForIdle()
    }

    private fun fill(month: YearMonth) {
        calendar.stored.clear()
        fun add(title: String, calendarId: Long, day: Int, last: Int = day) {
            val id = calendar.stored.size + 1L
            calendar.stored += FakeCalendar.event(id, title, "${month.atDay(day)}", "${month.atDay(last)}").copy(calendarId = calendarId)
        }
        add("Dentist", 1, 3)
        add("Design week", 2, 8, 11)
        add("Yoga", 3, 9)
        add("Mina's birthday", 1, 12)
        add("Planning", 2, 15)
        add("Yoga", 3, 16)
        add("Jeju trip", 1, 18, 22)
        add("Review", 2, 24)
        add("Yoga", 3, 23)
        add("Dinner", 1, 26)
        add("Ship 1.0", 2, 28)
    }

    private fun shot(name: String) = compose.savePng("readme-$name")

    @Test
    fun cover() {
        show()
        compose.onNodeWithText("RECENT").assertIsDisplayed()
        shot("cover")
    }

    @Test
    @Config(qualifiers = COVER_DARK)
    fun coverDark() {
        show()
        shot("cover-dark")
    }

    @Test
    fun letters() {
        show()
        compose.onNodeWithContentDescription("Letters. Slide along them to move through the list.").performTouchInput { down(Offset(width * 0.6f, height * 0.5f)) }
        compose.mainClock.advanceTimeBy(900)
        shot("letters")
    }

    @Test
    fun switches() {
        show()
        compose.onNodeWithContentDescription(SWITCHES).performTouchInput {
            down(Offset(width * 0.1f, height / 2f))
            moveBy(Offset(0f, -30f * density))
        }
        compose.mainClock.advanceTimeBy(400)
        shot("switches")
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun unfolded() {
        show()
        compose.onNodeWithText("Dentist").assertIsDisplayed()
        shot("unfolded")
    }

    @Test
    @Config(qualifiers = UNFOLDED_DARK)
    fun unfoldedDark() {
        show()
        shot("unfolded-dark")
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun editor() {
        show()
        compose.onNodeWithText("Planning").performTouchInput {
            down(center)
            up()
        }
        compose.waitForIdle()
        compose.onNodeWithText("Save").assertIsDisplayed()
        shot("editor")
    }

    @Test
    @Config(qualifiers = UPRIGHT)
    fun upright() {
        show()
        shot("upright")
    }

    @Test
    @Config(qualifiers = DESK)
    fun desk() {
        show()
        shot("desk")
    }
}
