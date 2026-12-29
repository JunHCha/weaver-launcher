package io.github.junhcha.weaver.launcher.ui

import android.app.Application
import android.content.ComponentName
import android.graphics.Bitmap
import android.os.Handler
import android.os.Looper
import android.view.PixelCopy
import androidx.activity.ComponentActivity
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsNotDisplayed
import androidx.compose.ui.test.click
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.junit4.AndroidComposeTestRule
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.longClick
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performImeAction
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipe
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import androidx.test.ext.junit.rules.ActivityScenarioRule
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.apps.AppEntry
import io.github.junhcha.weaver.launcher.apps.AppSource
import io.github.junhcha.weaver.launcher.apps.appKey
import io.github.junhcha.weaver.launcher.calendar.CalendarInfo
import io.github.junhcha.weaver.launcher.calendar.CalendarSource
import io.github.junhcha.weaver.launcher.calendar.EventItem
import io.github.junhcha.weaver.launcher.data.Store
import io.github.junhcha.weaver.launcher.dock.Dock
import io.github.junhcha.weaver.launcher.dock.SwitchPos
import io.github.junhcha.weaver.launcher.notices.NoticeOwner
import io.github.junhcha.weaver.launcher.notices.NoticeSource
import io.github.junhcha.weaver.launcher.pods.PodCharge
import io.github.junhcha.weaver.launcher.pods.PodsBattery
import io.github.junhcha.weaver.launcher.pods.PodsSource
import io.github.junhcha.weaver.launcher.theme.WeaverTheme
import java.io.File
import java.time.LocalDate
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestWatcher
import org.junit.runner.Description
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

private const val COVER = "w416dp-h656dp-420dpi"
private const val UNFOLDED = "w868dp-h656dp-land-420dpi"
/** Unfolded and turned upright, and folded lying on its side, less what the system bars take there. */
private const val STACKED = "w704dp-h884dp-port-420dpi"
private const val DESK = "w720dp-h420dp-land-420dpi"
internal const val SWITCHES = "App switches. Touch to see the app, slide up or down for the others."

internal fun app(label: String, removable: Boolean = true) =
    AppEntry(appKey("pkg.$label", "Main", 0), label, "pkg.$label", "Main", 0, removable)

internal class FakeApps : AppSource {
    val all = listOf(
        "Calculator", "Calendar", "Camera", "Chrome", "Clock", "Contacts", "Files", "Gallery", "Gmail", "KakaoTalk",
        "Maps", "Messages", "Notes", "Notion", "Phone", "Recorder", "YouTube", "카카오뱅크", "토스",
    ).mapTo(ArrayList()) { app(it) }.also { it += app("Settings", removable = false) }
    val launched = ArrayList<String>()
    val uninstalled = ArrayList<String>()
    val infoShown = ArrayList<String>()

    fun key(label: String) = all.first { it.label == label }.key

    override fun load() = all
    override fun onChange(listener: () -> Unit) = Unit
    override fun stop() = Unit
    override fun launch(app: AppEntry): Boolean = launched.add(app.label)
    override fun showInfo(app: AppEntry) { infoShown += app.label }
    override fun uninstall(app: AppEntry) { uninstalled += app.label }
    override fun icon(app: AppEntry, size: Int): Bitmap = sampleIcon(app.label, size)
    override fun defaultDock(apps: List<AppEntry>): Dock = Dock()
        .assign(key("Contacts"), 0, SwitchPos.UP).assign(key("Phone"), 0, SwitchPos.TAP).assign(key("Recorder"), 0, SwitchPos.DOWN)
        .assign(key("Messages"), 1, SwitchPos.TAP).assign(key("Camera"), 3, SwitchPos.TAP).assign(key("Chrome"), 4, SwitchPos.TAP)
}

internal class FakeCalendar(var granted: Boolean = true) : CalendarSource {
    val calendarList = listOf(
        CalendarInfo(1, "Personal", "me@example.com", primary = true, color = 0xFF4285F4.toInt()),
        CalendarInfo(2, "Work", "work@example.com", primary = false, color = 0xFF4285F4.toInt()),
        CalendarInfo(3, "My calendar", "Phone", primary = false, color = 0xFF33B679.toInt()),
        CalendarInfo(4, "Holidays", "me@example.com", primary = false, color = 0xFF4285F4.toInt(), writable = false),
    )
    val stored = arrayListOf(
        event(10, "Dentist", "2026-12-08"),
        event(11, "Jeju trip", "2026-12-11", "2026-12-14"),
        event(12, "Launch", "2026-12-09").copy(calendarId = 2),
        event(14, "Christmas", "2026-12-25").copy(calendarId = 4, editable = false),
        event(13, "Standup", "2026-12-02").copy(recurring = true, calendarId = 3),
    )
    val inserted = ArrayList<EventItem>()
    val deleted = ArrayList<Long>()

    override fun hasPermission() = granted
    override fun onChange(listener: () -> Unit) = Unit
    override fun stop() = Unit
    override fun calendars() = calendarList
    override fun events(from: LocalDate, to: LocalDate, hot: Set<Long>) =
        stored.filter { !it.end.isBefore(from) && !it.start.isAfter(to) }.map { it.copy(hot = it.eventId in hot) }

    override fun insert(calendarId: Long, title: String, start: LocalDate, end: LocalDate): Long {
        val item = EventItem(100L + inserted.size, title, start, end, true, 0, 0, calendarId)
        inserted += item
        stored += item
        return item.eventId
    }

    override fun update(event: EventItem, title: String, start: LocalDate, end: LocalDate): Boolean {
        stored.replaceAll { if (it.eventId == event.eventId) it.copy(title = title, start = start, end = end) else it }
        return true
    }

    override fun delete(eventId: Long): Boolean {
        deleted += eventId
        return stored.removeIf { it.eventId == eventId }
    }

    companion object {
        fun event(id: Long, title: String, start: String, end: String = start) =
            EventItem(id, title, LocalDate.parse(start), LocalDate.parse(end), true, 0, 0, 1)
    }
}

internal class FakePods(var granted: Boolean = true) : PodsSource {
    private var listener: ((PodsBattery?) -> Unit)? = null

    override val supported = true
    override fun hasPermission() = granted
    override fun start(listener: (PodsBattery?) -> Unit) { if (granted) this.listener = listener }
    override fun pause() = Unit
    override fun stop() = Unit
    fun report(battery: PodsBattery?) = listener!!(battery)
}

internal class FakeNotices(var access: Boolean = true) : NoticeSource {
    private var listener: (() -> Unit)? = null
    private var waiting = emptyMap<NoticeOwner, Int>()
    var asked = 0

    override fun hasAccess() = access
    override fun askAccess() { asked++ }
    override fun start(listener: () -> Unit) { this.listener = listener }
    override fun pause() { listener = null }
    override fun counts() = if (access) waiting else emptyMap()

    fun report(vararg counts: Pair<String, Int>) {
        waiting = counts.associate { (label, count) -> NoticeOwner("pkg.$label", 0) to count }
        listener!!()
    }
}

/** Saves the screen as a PNG when the build was started with -Dweaver.screenshotDir=<dir>. */
internal fun ComponentRule.savePng(name: String) {
    val dir = System.getProperty("weaver.screenshotDir") ?: return
    mainClock.advanceTimeBy(500)
    File(dir).mkdirs()
    waitForIdle()
    val window = activity.window
    val bitmap = Bitmap.createBitmap(window.decorView.width, window.decorView.height, Bitmap.Config.ARGB_8888)
    PixelCopy.request(window, bitmap, {}, Handler(Looper.getMainLooper()))
    shadowOf(Looper.getMainLooper()).idle()
    File(dir, "$name.png").outputStream().use { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }
}

internal typealias ComponentRule = AndroidComposeTestRule<ActivityScenarioRule<ComponentActivity>, ComponentActivity>

@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [36], qualifiers = COVER)
class LauncherScreenTest {
    /** The compose rule hosts the screen in a plain activity, which the test manifest has to know. */
    @get:Rule(order = 0)
    val registerActivity = object : TestWatcher() {
        override fun starting(description: Description) {
            val context = ApplicationProvider.getApplicationContext<Application>()
            shadowOf(context.packageManager).addActivityIfNotPresent(ComponentName(context.packageName, ComponentActivity::class.java.name))
        }
    }

    @get:Rule(order = 1)
    val compose = createAndroidComposeRule<ComponentActivity>()

    private val apps = FakeApps()
    private val calendar = FakeCalendar()
    private val pods = FakePods()
    private val notices = FakeNotices()
    private lateinit var vm: LauncherViewModel

    private fun show() {
        val context = ApplicationProvider.getApplicationContext<Application>()
        vm = LauncherViewModel(context, apps, calendar, pods, notices, Store(context)) { LocalDate.of(2026, 12, 9) }
        compose.setContent { WeaverTheme { Home(vm, onSetAsHome = {}) } }
        waitFor { vm.apps.isNotEmpty() && vm.dock.pinned.isNotEmpty() && (!calendar.granted || vm.calendars.isNotEmpty()) }
        compose.mainClock.advanceTimeBy(3_000)
        compose.waitForIdle()
    }

    /** Background loads finish off the main thread; their results land when the main looper is idled. */
    private fun waitFor(condition: () -> Boolean) {
        val deadline = System.currentTimeMillis() + 5_000
        while (!condition()) {
            check(System.currentTimeMillis() < deadline) { "condition not met within 5 s" }
            Thread.sleep(10)
            compose.waitForIdle()
        }
    }

    private fun shot(name: String) = compose.savePng(name)

    @Test
    fun `cover shows the list, search and switches, and a tap opens the app`() {
        show()
        compose.onNodeWithText("Search apps").assertIsDisplayed()
        compose.onNodeWithContentDescription(SWITCHES).assertIsDisplayed()
        shot("cover")

        compose.onNodeWithText("Calculator").performClick()
        compose.waitForIdle()

        assertEquals(listOf("Calculator"), apps.launched)
    }

    @Test
    fun `holding a switch shows its three apps and sliding up opens the upper one`() {
        show()
        val bar = compose.onNodeWithContentDescription(SWITCHES)
        bar.performTouchInput { down(Offset(width * 0.1f, height / 2f)) }
        compose.mainClock.advanceTimeBy(300)
        compose.onNodeWithText("Recorder").assertIsDisplayed()
        compose.onNodeWithText("Phone").assertIsDisplayed()
        shot("switch-hold")

        bar.performTouchInput { moveBy(Offset(0f, -24.dp.toPx())) }
        compose.mainClock.advanceTimeBy(300)
        shot("switch-up")
        bar.performTouchInput { up() }
        compose.waitForIdle()

        assertEquals(listOf("Contacts"), apps.launched)
        compose.onAllNodesWithText("Recorder").assertCountEquals(0)
    }

    @Test
    fun `lifting on a switch opens its tap app and sliding away sideways opens nothing`() {
        show()
        val bar = compose.onNodeWithContentDescription(SWITCHES)
        bar.performTouchInput {
            down(Offset(width * 0.3f, height / 2f))
            moveBy(Offset(60.dp.toPx(), 0f))
            up()
        }
        compose.waitForIdle()
        assertTrue(apps.launched.isEmpty())

        bar.performTouchInput { click(Offset(width * 0.3f, height / 2f)) }
        compose.waitForIdle()
        assertEquals(listOf("Messages"), apps.launched)

        // The middle switch is empty: nothing happens.
        bar.performTouchInput { click(Offset(width * 0.5f, height / 2f)) }
        compose.waitForIdle()
        assertEquals(listOf("Messages"), apps.launched)
    }

    @Test
    fun `long press offers assign, info and uninstall, and assigning fills the chosen slot`() {
        show()
        compose.onNodeWithText("Clock").performTouchInput { longClick() }
        compose.waitForIdle()
        assertTrue(apps.launched.isEmpty())
        compose.onNodeWithText("App info").assertIsDisplayed()
        compose.onNodeWithText("Uninstall").assertIsDisplayed()
        shot("row-menu")

        compose.onNodeWithText("Assign to switch").performClick()
        compose.onNodeWithText("Put Clock on a switch").assertIsDisplayed()
        shot("assign")
        compose.onNodeWithContentDescription("Switch 3, tap. Now empty").performClick()
        compose.waitForIdle()

        assertEquals(apps.key("Clock"), vm.dock[2, SwitchPos.TAP])
        compose.onAllNodesWithText("Put Clock on a switch").assertCountEquals(0)

        compose.onNodeWithContentDescription(SWITCHES).performTouchInput { click(Offset(width * 0.5f, height / 2f)) }
        compose.waitForIdle()
        assertEquals(listOf("Clock"), apps.launched)
    }

    @Test
    fun `uninstall and app info go to the system for that app`() {
        show()
        compose.onNodeWithText("Chrome").performTouchInput { longClick() }
        compose.onNodeWithText("Uninstall").performClick()
        compose.onNodeWithText("Chrome").performTouchInput { longClick() }
        compose.onNodeWithText("App info").performClick()
        compose.waitForIdle()
        assertEquals(listOf("Chrome"), apps.uninstalled)
        assertEquals(listOf("Chrome"), apps.infoShown)
        compose.onAllNodesWithText("App info").assertCountEquals(0)
    }

    @Test
    fun `search narrows the list and go opens the first match`() {
        show()
        compose.onNodeWithContentDescription("Search apps").performTextInput("not")
        compose.waitForIdle()
        compose.onNodeWithText("2 RESULTS").assertIsDisplayed()
        compose.onNodeWithText("Notes").assertIsDisplayed()
        shot("search")
        compose.onNodeWithContentDescription("Search apps").performImeAction()
        compose.waitForIdle()
        assertEquals(listOf("Notes"), apps.launched)
        assertEquals("", vm.query)
    }

    @Test
    fun `airpods battery stands beside the date and leaves the list where it is`() {
        show()
        vm.onShown()
        compose.onAllNodesWithContentDescription("Show AirPods battery").assertCountEquals(0)
        val top = compose.onNodeWithText("Calculator").fetchSemanticsNode().positionInRoot.y

        pods.report(PodsBattery(PodCharge(80, false), PodCharge(20, false), PodCharge(100, true)))
        compose.mainClock.advanceTimeBy(1_500)
        compose.onNodeWithContentDescription("AirPods battery. Left 80%, Right 20%, Case 100% charging").assertIsDisplayed()
        assertEquals(top, compose.onNodeWithText("Calculator").fetchSemanticsNode().positionInRoot.y)
        ringsBesideDate()
        shot("cover-airpods")

        // Both buds out of the case: the case no longer reports.
        pods.report(PodsBattery(PodCharge(80, false), PodCharge(20, false)))
        compose.waitForIdle()
        compose.onNodeWithContentDescription("AirPods battery. Left 80%, Right 20%").assertIsDisplayed()
        // Its ring keeps its place, empty.
        shot("cover-airpods-no-case")

        pods.report(null)
        compose.mainClock.advanceTimeBy(1_500)
        compose.waitForIdle()
        compose.onAllNodesWithContentDescription("AirPods battery", substring = true).assertCountEquals(0)
        assertEquals(top, compose.onNodeWithText("Calculator").fetchSemanticsNode().positionInRoot.y)
    }

    @Test
    fun `airpods battery is offered until its permission was asked for once`() {
        pods.granted = false
        show()
        compose.onNodeWithContentDescription("Show AirPods battery").assertIsDisplayed()
        shot("cover-airpods-offer")

        vm.onPodsPermission()
        compose.mainClock.advanceTimeBy(1_500)
        compose.waitForIdle()
        compose.onAllNodesWithContentDescription("Show AirPods battery").assertCountEquals(0)
        assertTrue(Store(ApplicationProvider.getApplicationContext()).podsAsked)
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `airpods battery fits the narrower unfolded list`() {
        show()
        vm.onShown()
        pods.report(PodsBattery(PodCharge(100, true), PodCharge(100, true), PodCharge(100, true)))
        compose.mainClock.advanceTimeBy(1_500)
        compose.onNodeWithContentDescription("AirPods battery", substring = true).assertIsDisplayed()
        ringsBesideDate()
        shot("unfolded-airpods")
    }

    private fun many() = notices.report("KakaoTalk" to 12, "Gmail" to 8, "Messages" to 3, "Notion" to 2, "Phone" to 1, "Gallery" to 1, "Gone" to 40)

    private fun settle(condition: () -> Boolean) {
        waitFor(condition)
        compose.mainClock.advanceTimeBy(600)
        compose.waitForIdle()
    }

    private fun pass(millis: Long = 1_500) {
        compose.mainClock.advanceTimeBy(millis)
        compose.waitForIdle()
    }

    private fun firstApp() = compose.onNodeWithText("Calculator").fetchSemanticsNode().positionInRoot.y

    private fun showsNotices(shown: Boolean) {
        val title = compose.onAllNodesWithText("NOTIFICATIONS")
        if (shown) title.onFirst().assertIsDisplayed() else assertTrue(title.fetchSemanticsNodes().none { it.boundsInRoot.height > 0 })
    }

    @Test
    fun `the bell counts what waits beside the clock and leaves the apps where they are`() {
        show()
        vm.onShown()
        val top = firstApp()
        many()
        settle { vm.waiting.isNotEmpty() }
        val bell = bounds("6 apps with notifications")
        assertTrue(clock().right < bell.left)
        assertEquals(bounds(SWITCHES).right, bell.right, 1f)
        assertEquals(top, firstApp())
        showsNotices(false)
        shot("cover-bell")

        // More apps, or none any more, change the bell and still not the list.
        notices.report("KakaoTalk" to 2, "Gmail" to 1)
        settle { vm.waiting.size == 2 }
        compose.onNodeWithContentDescription("2 apps with notifications").assertIsDisplayed()
        assertEquals(top, firstApp())
        notices.report()
        settle { vm.waiting.isEmpty() }
        compose.onAllNodesWithContentDescription("notification", substring = true).assertCountEquals(0)
        assertEquals(top, firstApp())
    }

    @Test
    fun `the bell leads to the notifications from anywhere in the list and steps back while they are in view`() {
        show()
        vm.onShown()
        many()
        settle { vm.waiting.isNotEmpty() }
        val top = firstApp()
        compose.onNodeWithText("Calculator").performTouchInput { swipe(center, center.copy(y = center.y - 900f), 200) }
        compose.waitForIdle()
        compose.onNodeWithContentDescription("6 apps with notifications").performClick()
        pass()

        showsNotices(true)
        compose.onAllNodesWithContentDescription("6 apps with notifications").assertCountEquals(0)
        val rows = listOf("KakaoTalk", "Gmail", "Messages", "Notion", "Gallery", "Phone").map { compose.onAllNodesWithText(it).onFirst().fetchSemanticsNode().boundsInRoot.top }
        assertEquals(rows.sorted(), rows)
        // All six and the start of the letters are on one screen.
        assertTrue(firstApp() > rows.last())
        assertTrue(compose.onNodeWithText("Calculator").fetchSemanticsNode().boundsInRoot.bottom < bounds(SWITCHES).top)
        shot("cover-notices")

        compose.onAllNodesWithText("Notion").onFirst().performClick()
        assertEquals(listOf("Notion"), apps.launched)

        // Home goes back to the letters, and so does coming back from an app.
        vm.onHomePressed()
        pass()
        showsNotices(false)
        assertEquals(top, firstApp())
        compose.onNodeWithContentDescription("6 apps with notifications").performClick()
        pass()
        showsNotices(true)
        vm.onHidden()
        vm.onShown()
        pass()
        showsNotices(false)
        assertEquals(top, firstApp())

        // A finger gets there too: it is the top of the list.
        compose.onNodeWithText("Calculator").performTouchInput { swipe(center, center.copy(y = center.y + 700f), 200) }
        pass()
        showsNotices(true)
        compose.onAllNodesWithContentDescription("6 apps with notifications").assertCountEquals(0)

        // Read elsewhere meanwhile, they leave the letters behind.
        notices.report()
        settle { vm.waiting.isEmpty() }
        assertEquals(top, firstApp())
    }

    @Test
    fun `letters still lead to their apps with notifications above them`() {
        show()
        vm.onShown()
        many()
        settle { vm.waiting.isNotEmpty() }
        compose.onNodeWithContentDescription(letters).performTouchInput {
            down(Offset(width * 0.6f, height * 0.5f))
            up()
        }
        pass()
        // Its header first, right at the top of the list, then its apps.
        val header = compose.onAllNodesWithText("N").fetchSemanticsNodes().minBy { it.boundsInRoot.left }.boundsInRoot
        val app = compose.onNodeWithText("Notes").assertIsDisplayed().fetchSemanticsNode().boundsInRoot
        assertTrue(header.top < app.top && app.top - header.top < 60 * compose.density.density)
        showsNotices(false)
        compose.onNodeWithContentDescription("6 apps with notifications").assertIsDisplayed()
    }

    @Test
    fun `past six apps the list keeps the rest in one line`() {
        show()
        vm.onShown()
        val all = listOf("KakaoTalk", "Gmail", "Messages", "Notion", "Phone", "Gallery", "Files", "Maps", "Clock")
        notices.report(*all.take(7).mapIndexed { i, app -> app to 20 - i }.toTypedArray())
        settle { vm.waiting.size == 7 }
        compose.onNodeWithContentDescription("7 apps with notifications").performClick()
        pass()
        // The seventh alone takes no more room than a line about it.
        compose.onAllNodesWithText("more", substring = true).assertCountEquals(0)
        compose.onAllNodesWithText("Files").onFirst().assertIsDisplayed()

        notices.report(*all.mapIndexed { i, app -> app to 20 - i }.toTypedArray())
        settle { vm.waiting.size == 9 }
        compose.onNodeWithText("3 more").assertIsDisplayed()
        shot("cover-notices-more")
        compose.onNodeWithText("3 more").performClick()
        pass(300)
        compose.onAllNodesWithText("more", substring = true).assertCountEquals(0)
        assertTrue(vm.waitingAll)
        vm.onHidden()
        assertTrue(!vm.waitingAll)
    }

    @Test
    fun `notifications are offered until the access is on, or the person was sent to its setting twice`() {
        notices.access = false
        show()
        vm.onShown()
        compose.waitForIdle()
        shot("cover-notices-offer")
        compose.onNodeWithContentDescription("Show notifications").performClick()
        assertEquals(1, notices.asked)
        // Back without having turned it on.
        vm.onHidden()
        vm.onShown()
        compose.waitForIdle()
        compose.onNodeWithContentDescription("Show notifications").performClick()
        vm.onHidden()
        vm.onShown()
        compose.waitForIdle()
        compose.onAllNodesWithContentDescription("Show notifications").assertCountEquals(0)

        notices.access = true
        vm.onHidden()
        vm.onShown()
        many()
        settle { vm.waiting.isNotEmpty() }
        compose.onNodeWithContentDescription("6 apps with notifications").assertIsDisplayed()
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `bell and battery fit the narrower unfolded list`() {
        show()
        vm.onShown()
        pods.report(PodsBattery(PodCharge(100, true), PodCharge(100, true), PodCharge(100, true)))
        notices.report("KakaoTalk" to 120, "Gmail" to 88)
        settle { vm.waiting.isNotEmpty() }
        ringsBesideDate()
        val bell = bounds("2 apps with notifications")
        assertTrue(bell.left > clock().right)
        assertEquals(bounds(SWITCHES).right, bell.right, 1f)
        shot("unfolded-bell")
    }

    @Test
    @Config(qualifiers = STACKED)
    fun `upright, bell and battery share the line under the date and the list goes to the notifications`() {
        show()
        vm.onShown()
        many()
        pods.report(PodsBattery(PodCharge(90, false), PodCharge(80, false), PodCharge(60, false)))
        settle { vm.waiting.isNotEmpty() }
        val bell = bounds("6 apps with notifications")
        val battery = bounds("AirPods battery. Left 90%, Right 80%, Case 60%")
        val time = clock()
        assertTrue(bell.top > time.bottom)
        assertEquals(time.left, bell.left, 1f)
        assertEquals(bell.center.y, battery.center.y, compose.density.density)
        assertTrue(bell.right < battery.left)
        shot("stacked-bell")
        compose.onNodeWithContentDescription("6 apps with notifications").performClick()
        pass()
        val title = compose.onNodeWithText("NOTIFICATIONS").assertIsDisplayed().fetchSemanticsNode().boundsInRoot
        assertTrue(title.left > bounds(SWITCHES).right)
        assertEquals(time.left, bounds("AirPods battery. Left 90%, Right 80%, Case 60%").left, 1f)
        assertEquals(time.top, clock().top)
        shot("stacked-notices")
    }

    @Test
    @Config(qualifiers = DESK)
    fun `on the desk the bell brings the apps out on its own line`() {
        show()
        vm.onShown()
        many()
        pods.report(PodsBattery(PodCharge(90, false), PodCharge(80, false), PodCharge(60, false)))
        settle { vm.waiting.isNotEmpty() }
        val bell = bounds("6 apps with notifications")
        val time = clock()
        shot("desk-bell")
        compose.onNodeWithContentDescription("6 apps with notifications").performClick()
        pass()
        val chat = bounds("KakaoTalk, 12 notifications")
        val mail = bounds("Gmail, 8 notifications")
        assertEquals(bell.center.y, chat.center.y, 2 * compose.density.density)
        assertTrue(chat.left > bell.left && mail.left > chat.right)
        assertEquals(time.top, clock().top)
        compose.onAllNodesWithContentDescription("AirPods battery", substring = true).assertCountEquals(0)
        shot("desk-notices")
        compose.onNodeWithContentDescription("Gmail, 8 notifications").performClick()
        assertEquals(listOf("Gmail"), apps.launched)

        compose.onNodeWithContentDescription("6 apps with notifications").performClick()
        pass()
        compose.onNodeWithContentDescription("AirPods battery", substring = true).assertIsDisplayed()
        compose.onAllNodesWithContentDescription("KakaoTalk, 12 notifications").assertCountEquals(0)
        vm.toggleWaiting()
        assertTrue(vm.dismiss())
        assertTrue(!vm.waitingOpen)
    }

    @Test
    @Config(qualifiers = "w416dp-h656dp-night-420dpi")
    fun `dark cover`() {
        show()
        compose.onNodeWithText("Search apps").assertIsDisplayed()
        shot("cover-dark")
        vm.onShown()
        many()
        settle { vm.waiting.isNotEmpty() }
        compose.onNodeWithContentDescription("6 apps with notifications").performClick()
        pass()
        showsNotices(true)
        shot("cover-notices-dark")
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `unfolded shows the month with event titles beside the app list`() {
        show()
        compose.onNodeWithText("December 2026").assertIsDisplayed()
        compose.onNodeWithText("Dentist").assertIsDisplayed()
        compose.onNodeWithText("Launch").assertIsDisplayed()
        compose.onAllNodesWithText("Jeju trip").assertCountEquals(2)
        compose.onNodeWithText("Search apps").assertIsDisplayed()
        shot("unfolded")

        compose.onNodeWithContentDescription("Next month").performClick()
        waitFor { vm.events.isEmpty() }
        compose.onNodeWithText("January 2027").assertIsDisplayed()
        compose.onNodeWithText("Today").performClick()
        compose.onNodeWithText("December 2026").assertIsDisplayed()
    }

    private val letters = "Letters. Slide along them to move through the list."

    @Test
    fun `search sits below the switches`() {
        show()
        val search = compose.onNodeWithContentDescription("Search apps").fetchSemanticsNode().boundsInRoot
        val switches = compose.onNodeWithContentDescription(SWITCHES).fetchSemanticsNode().boundsInRoot
        assertTrue(switches.bottom <= search.top)
    }

    @Test
    fun `holding the letters moves the list and steps them in from under the finger`() {
        show()
        val resting = compose.onNodeWithContentDescription("Jump to M").fetchSemanticsNode().boundsInRoot
        val strip = compose.onNodeWithContentDescription(letters)
        strip.performTouchInput { down(Offset(width * 0.6f, height * 0.5f)) }
        compose.mainClock.advanceTimeBy(400)
        shot("letters-held")
        val held = compose.onNodeWithContentDescription("Jump to M").fetchSemanticsNode().boundsInRoot
        assertTrue("moved ${resting.right - held.right}", resting.center.x - held.center.x > with(compose.density) { 38.dp.toPx() })
        strip.performTouchInput { up() }
        compose.waitForIdle()
        assertTrue(apps.launched.isEmpty())
    }

    @Test
    fun `a full alphabet still fits beside the list`() {
        apps.all += ('A'..'Z').map { app("$it app") } + "가나다라마바사아자차하".map { app("$it 앱") }
        show()
        val strip = compose.onNodeWithContentDescription(letters)
        val column = strip.fetchSemanticsNode().boundsInRoot
        val firstRow = compose.onNodeWithText("A app").fetchSemanticsNode().boundsInRoot
        val bar = compose.onNodeWithContentDescription(SWITCHES).fetchSemanticsNode().boundsInRoot
        assertTrue("the letters start below the clock, with the list", column.top > firstRow.top - with(compose.density) { 72.dp.toPx() })
        assertTrue(column.bottom <= bar.top)
        shot("letters-many")

        // The list runs to the letter, it does not appear there.
        compose.mainClock.autoAdvance = false
        strip.performTouchInput { down(Offset(width * 0.6f, height * 0.5f)) }
        compose.mainClock.advanceTimeBy(64)
        compose.onAllNodesWithText("U app").assertCountEquals(0)
        compose.onAllNodesWithText("A app").assertCountEquals(0)
        shot("letters-many-running")
        compose.mainClock.advanceTimeBy(1_500)
        compose.onNodeWithText("U app").assertIsDisplayed()
        compose.mainClock.autoAdvance = true
        shot("letters-many-held")
        strip.performTouchInput { moveTo(Offset(width * 0.6f, height * 0.02f)) }
        compose.waitForIdle()
        compose.onNodeWithText("A app").assertIsDisplayed()
        shot("letters-many-top")
        strip.performTouchInput { up() }
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `swiping the month turns it and never opens the event card`() {
        show()
        val day = compose.onNodeWithText("16")
        day.performTouchInput { swipe(center, center - Offset(180.dp.toPx(), 0f), 200) }
        compose.waitForIdle()
        assertNull(vm.editor)
        compose.onNodeWithText("January 2027").assertIsDisplayed()

        day.performTouchInput { swipe(center, center + Offset(180.dp.toPx(), 10.dp.toPx()), 200) }
        compose.waitForIdle()
        assertNull(vm.editor)
        compose.onNodeWithText("December 2026").assertIsDisplayed()

        // Going out and coming back to the same spot is still not a tap.
        day.performTouchInput {
            down(center)
            moveBy(Offset(-90.dp.toPx(), 0f))
        }
        compose.mainClock.advanceTimeBy(50)
        shot("month-pulled")
        day.performTouchInput {
            moveBy(Offset(90.dp.toPx(), 0f), delayMillis = 300)
            up()
        }
        compose.waitForIdle()
        assertNull(vm.editor)
        compose.onNodeWithText("December 2026").assertIsDisplayed()

        // A short, slow or upright drag changes nothing at all.
        day.performTouchInput { swipe(center, center + Offset(30.dp.toPx(), 0f), 1_500) }
        day.performTouchInput { swipe(center, center + Offset(0f, 120.dp.toPx()), 200) }
        compose.waitForIdle()
        assertNull(vm.editor)
        compose.onNodeWithText("December 2026").assertIsDisplayed()

        // With the card open the month stays, so nothing typed is lost.
        day.performTouchInput { click() }
        compose.waitForIdle()
        day.performTouchInput { swipe(center, center - Offset(180.dp.toPx(), 0f), 200) }
        compose.waitForIdle()
        assertTrue(vm.editor != null)
        compose.onNodeWithText("December 2026").assertIsDisplayed()
    }

    private fun bounds(description: String) = compose.onNodeWithContentDescription(description).fetchSemanticsNode().boundsInRoot

    private fun clock() = compose.onNode(hasContentDescription(":", substring = true)).fetchSemanticsNode().boundsInRoot

    /** At the far end of the date's line, clear of the date and of the list. */
    private fun ringsBesideDate() {
        val rings = compose.onNodeWithContentDescription("AirPods battery", substring = true).fetchSemanticsNode().boundsInRoot
        val date = compose.onAllNodesWithText(", December", substring = true).onFirst().fetchSemanticsNode().boundsInRoot
        assertTrue(rings.top > clock().center.y)
        assertTrue("date ${date.right}, rings ${rings.left}", rings.left > date.right)
        assertEquals(date.center.y, rings.center.y, 2 * compose.density.density)
        assertEquals(bounds(SWITCHES).right, rings.right, 1f)
        assertTrue(rings.bottom < compose.onNodeWithText("Calculator").fetchSemanticsNode().boundsInRoot.top)
        assertTrue(rings.height < 24 * compose.density.density)
    }

    @Test
    @Config(qualifiers = DESK)
    fun `airpods battery on the desk stands between the clock and the switches`() {
        show()
        vm.onShown()
        pods.report(PodsBattery(PodCharge(100, true), PodCharge(90, false), PodCharge(70, false)))
        compose.mainClock.advanceTimeBy(2_000)
        val rings = compose.onNodeWithContentDescription("AirPods battery", substring = true).assertIsDisplayed().fetchSemanticsNode().boundsInRoot
        assertTrue(rings.top > clock().bottom)
        assertTrue(rings.bottom < bounds(SWITCHES).top)
        shot("desk-airpods")
    }

    /** The clock is large, stays within the switches' width with its seconds, and keeps clear of both ends. */
    private fun clockFills(top: Float) {
        val clock = clock()
        val switches = bounds(SWITCHES)
        assertTrue(clock.height > 60 * compose.density.density)
        assertTrue(clock.right <= switches.right + 1f)
        assertTrue(clock.top - top > 30 * compose.density.density)
        assertTrue(switches.top - clock.bottom > 40 * compose.density.density)
    }

    @Test
    @Config(qualifiers = STACKED)
    fun `unfolded and upright puts the month above the apps`() {
        show()
        val month = compose.onNodeWithText("December 2026").fetchSemanticsNode().boundsInRoot
        val row = compose.onNodeWithText("Calculator").fetchSemanticsNode().boundsInRoot
        assertTrue(month.bottom < row.top)
        assertTrue(compose.onNodeWithText("31").fetchSemanticsNode().boundsInRoot.bottom < row.top)
        // The list stands beside the switches, so it keeps its height.
        assertTrue(bounds(SWITCHES).right <= row.left)
        clockFills(month.bottom)
        shot("stacked")

        compose.onNodeWithText("16").performTouchInput { click() }
        compose.waitForIdle()
        compose.onNodeWithText("Save").assertIsDisplayed()
        shot("stacked-editor")
        compose.onNodeWithText("Cancel").performClick()

        compose.onNodeWithContentDescription(SWITCHES).performTouchInput { down(Offset(width * 0.1f, height / 2f)) }
        compose.mainClock.advanceTimeBy(300)
        shot("stacked-switch")
        compose.onNodeWithContentDescription(SWITCHES).performTouchInput { up() }
        compose.waitForIdle()
        assertEquals(listOf("Phone"), apps.launched)
    }

    @Test
    @Config(qualifiers = STACKED)
    fun `searching upright gives the apps the whole screen and gives the month back afterwards`() {
        show()
        compose.onNodeWithContentDescription("Search apps").performTextInput("not")
        compose.mainClock.advanceTimeBy(500)
        compose.onNodeWithText("December 2026").assertIsNotDisplayed()
        compose.onNodeWithText("Notes").assertIsDisplayed()
        shot("stacked-search")
        compose.onNodeWithContentDescription("Search apps").performImeAction()
        compose.mainClock.advanceTimeBy(500)
        assertEquals(listOf("Notes"), apps.launched)
        compose.onNodeWithText("December 2026").assertIsDisplayed()
    }

    @Test
    @Config(qualifiers = STACKED)
    fun `airpods battery upright sits under the date and leaves the list where it is`() {
        show()
        vm.onShown()
        val top = compose.onNodeWithText("Calculator").fetchSemanticsNode().positionInRoot.y
        pods.report(PodsBattery(PodCharge(100, true), PodCharge(100, true), PodCharge(100, true)))
        compose.mainClock.advanceTimeBy(1_500)
        val line = compose.onNodeWithContentDescription("AirPods battery", substring = true).assertIsDisplayed().fetchSemanticsNode().boundsInRoot
        val switches = bounds(SWITCHES)
        assertTrue(line.bottom < switches.top)
        assertTrue(line.top > clock().bottom)
        assertEquals(clock().left, line.left, 1f)
        // All three full and charging is as wide as it gets: still gathered at the start of the line.
        assertTrue(line.width < switches.width * 0.6f)
        assertEquals(top, compose.onNodeWithText("Calculator").fetchSemanticsNode().positionInRoot.y)
        shot("stacked-airpods")

        compose.onNodeWithContentDescription(SWITCHES).performTouchInput { down(Offset(width * 0.1f, height / 2f)) }
        compose.mainClock.advanceTimeBy(300)
        shot("stacked-airpods-switch")
    }

    @Test
    @Config(qualifiers = DESK)
    fun `folded on its side shows only the month, the clock and the switches`() {
        show()
        compose.onNodeWithText("December 2026").assertIsDisplayed()
        compose.onNodeWithText("Dentist").assertIsDisplayed()
        compose.onAllNodesWithText("Search apps").assertCountEquals(0)
        compose.onAllNodesWithText("Calculator").assertCountEquals(0)
        clockFills(0f)
        shot("desk")

        compose.onNodeWithContentDescription(SWITCHES).performTouchInput { down(Offset(width * 0.1f, height / 2f)) }
        compose.mainClock.advanceTimeBy(300)
        compose.onNodeWithText("Recorder").assertIsDisplayed()
        shot("desk-switch")
        compose.onNodeWithContentDescription(SWITCHES).performTouchInput { up() }
        compose.waitForIdle()
        assertEquals(listOf("Phone"), apps.launched)

        compose.onNodeWithText("Dentist").performTouchInput { click() }
        compose.waitForIdle()
        compose.onNodeWithText("Save").assertIsDisplayed()
        shot("desk-editor")
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `each calendar has its own color and read-only ones cannot take events`() {
        show()
        assertEquals(4, vm.calendarColors.values.toSet().size)
        assertEquals(listOf(1L, 2L, 3L), vm.calendars.map { it.id })
    }

    @Test
    @Config(qualifiers = "w868dp-h656dp-land-night-420dpi")
    fun `dark unfolded`() {
        show()
        compose.onNodeWithText("Christmas").assertIsDisplayed()
        shot("unfolded-dark")
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `tapping a day adds an event with dates and a chosen calendar`() {
        show()
        compose.onNodeWithText("16").performTouchInput { click() }
        compose.waitForIdle()
        compose.onNodeWithText("Starts").assertIsDisplayed()
        compose.onAllNodesWithText("Wed, Dec 16").assertCountEquals(2)
        compose.onNodeWithText("Personal").assertIsDisplayed()

        compose.onNodeWithContentDescription("Event title").performTextInput("Offsite")
        compose.onNodeWithContentDescription("Ends one day later").performClick()
        compose.onNodeWithContentDescription("Ends one day later").performClick()
        compose.onNodeWithText("Fri, Dec 18").assertIsDisplayed()
        compose.onNodeWithText("Personal").performClick()
        shot("editor-calendars")
        compose.onNodeWithText("Work").performClick()
        shot("editor")
        compose.onNodeWithText("Save").performClick()
        waitFor { calendar.inserted.isNotEmpty() && vm.events.any { it.title == "Offsite" } }

        val saved = calendar.inserted.single()
        assertEquals("Offsite", saved.title)
        assertEquals(LocalDate.of(2026, 12, 16) to LocalDate.of(2026, 12, 18), saved.start to saved.end)
        assertEquals(2L, saved.calendarId)
        assertNull(vm.editor)
        compose.onNodeWithText("Offsite").assertIsDisplayed()
        shot("unfolded-saved")
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `tapping an event bar edits or deletes that event`() {
        show()
        compose.onNodeWithText("Dentist").performTouchInput { click() }
        compose.waitForIdle()
        compose.onAllNodesWithText("Tue, Dec 8").assertCountEquals(2)
        shot("editor-existing")
        compose.onNodeWithText("Delete").performClick()
        waitFor { calendar.deleted.isNotEmpty() && vm.events.none { it.eventId == 10L } }
        assertEquals(listOf(10L), calendar.deleted)
        compose.onAllNodesWithText("Dentist").assertCountEquals(0)
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `a repeating event can be renamed but keeps its dates and cannot be deleted here`() {
        show()
        compose.onNodeWithText("Standup").performTouchInput { click() }
        compose.waitForIdle()
        compose.onNodeWithText("Change dates in Calendar").assertIsDisplayed()
        compose.onAllNodesWithText("Delete").assertCountEquals(0)
        compose.onAllNodesWithText("Starts one day later").assertCountEquals(0)
    }

    @Test
    @Config(qualifiers = UNFOLDED)
    fun `without calendar access the month asks for it`() {
        calendar.granted = false
        show()
        compose.onNodeWithText("Allow calendar access").assertIsDisplayed()
        compose.onAllNodesWithText("Dentist").assertCountEquals(0)
        shot("unfolded-no-access")
    }
}
