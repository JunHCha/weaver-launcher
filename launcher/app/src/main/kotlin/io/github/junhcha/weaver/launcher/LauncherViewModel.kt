package io.github.junhcha.weaver.launcher

import android.app.Application
import android.content.Intent
import android.content.pm.PackageManager
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import io.github.junhcha.weaver.launcher.apps.AppEntry
import io.github.junhcha.weaver.launcher.apps.AppRepository
import io.github.junhcha.weaver.launcher.apps.AppSource
import io.github.junhcha.weaver.launcher.apps.buildAppList
import io.github.junhcha.weaver.launcher.calendar.CalendarInfo
import io.github.junhcha.weaver.launcher.calendar.CalendarRepository
import io.github.junhcha.weaver.launcher.calendar.CalendarSource
import io.github.junhcha.weaver.launcher.calendar.EventItem
import io.github.junhcha.weaver.launcher.calendar.calendarColors
import io.github.junhcha.weaver.launcher.calendar.monthCells
import io.github.junhcha.weaver.launcher.data.Store
import io.github.junhcha.weaver.launcher.dock.SwitchPos
import io.github.junhcha.weaver.launcher.notices.NoticeOwner
import io.github.junhcha.weaver.launcher.notices.NoticeRepository
import io.github.junhcha.weaver.launcher.notices.NoticeSource
import io.github.junhcha.weaver.launcher.notices.Waiting
import io.github.junhcha.weaver.launcher.notices.waitingApps
import io.github.junhcha.weaver.launcher.pods.PodsBattery
import io.github.junhcha.weaver.launcher.pods.PodsRepository
import io.github.junhcha.weaver.launcher.pods.PodsSource
import java.text.Collator
import java.time.DayOfWeek
import java.time.LocalDate
import java.time.YearMonth
import java.time.temporal.WeekFields
import java.util.Locale
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

enum class DateField { START, END }

/** Apps listed under NOTIFICATIONS before the rest is folded into one line: as many as fit the folded phone at once. */
const val WAITING_SHOWN = 6

/** Sent to the setting this often, the person knows the way or does not want it. The first time an APK from the web may be refused there. */
private const val NOTICE_ASKS = 2

private const val ICON_PIXELS = 96

private fun later(a: LocalDate, b: LocalDate) = if (a.isAfter(b)) a else b

private fun earlier(a: LocalDate, b: LocalDate) = if (a.isBefore(b)) a else b

/** The event card open over the calendar. [event] is null while adding a new one. */
data class EditorState(
    val cell: Int,
    val event: EventItem?,
    val title: String,
    val start: LocalDate,
    val end: LocalDate,
    val hot: Boolean,
    val calendarId: Long,
    val field: DateField = DateField.END,
    val pickingCalendar: Boolean = false,
) {
    val datesLocked: Boolean get() = event?.recurring == true
}

class LauncherViewModel(
    app: Application,
    private val appRepo: AppSource,
    private val calendarRepo: CalendarSource,
    private val podsRepo: PodsSource,
    private val noticeRepo: NoticeSource,
    private val store: Store,
    private val clock: () -> LocalDate = LocalDate::now,
) : AndroidViewModel(app) {
    constructor(app: Application) : this(app, AppRepository(app), CalendarRepository(app), PodsRepository(app), NoticeRepository(app), Store(app))

    private val collator = Collator.getInstance().apply { strength = Collator.SECONDARY }
    private val labelOrder = Comparator<String> { a, b -> collator.compare(a, b) }

    var apps by mutableStateOf<List<AppEntry>>(emptyList())
        private set
    var dock by mutableStateOf(store.dock)
        private set
    var query by mutableStateOf("")
    var menuRow by mutableStateOf<String?>(null)
    var assigning by mutableStateOf<AppEntry?>(null)
    var isDefaultHome by mutableStateOf(true)
        private set

    /** Goes up each time Home is pressed while the launcher is already showing. */
    var homeTick by mutableIntStateOf(0)
        private set

    /** Goes up each time the launcher leaves the screen. */
    var hiddenTick by mutableIntStateOf(0)
        private set

    val appsByKey by derivedStateOf { apps.associateBy { it.key } }
    val appList by derivedStateOf { buildAppList(apps, query, labelOrder) }

    val firstDay: DayOfWeek = WeekFields.of(Locale.getDefault()).firstDayOfWeek
    var today: LocalDate by mutableStateOf(clock())
        private set
    var month: YearMonth by mutableStateOf(YearMonth.from(clock()))
        private set
    var events by mutableStateOf<List<EventItem>>(emptyList())
        private set
    /** Calendars events can be added to. */
    var calendars by mutableStateOf<List<CalendarInfo>>(emptyList())
        private set
    /** Color of every calendar by id, read-only ones included. */
    var calendarColors by mutableStateOf<Map<Long, Int>>(emptyMap())
        private set
    var calendarGranted by mutableStateOf(calendarRepo.hasPermission())
        private set
    var editor by mutableStateOf<EditorState?>(null)
        private set
    val cells by derivedStateOf { monthCells(month, firstDay) }

    private var notices by mutableStateOf<Map<NoticeOwner, Int>>(emptyMap())
    private var icons by mutableStateOf<Map<String, ImageBitmap>>(emptyMap())
    private val noticeLock = Mutex()

    /** Apps with notifications waiting, the most first. */
    val waiting: List<Waiting> by derivedStateOf { waitingApps(apps, notices) }

    /** Whether the apps behind the bell are out on a screen that has no list to show them in. */
    var waitingOpen by mutableStateOf(false)
        private set

    /** Whether the list shows all of [waiting], also past [WAITING_SHOWN]. */
    var waitingAll by mutableStateOf(false)
        private set

    /** Whether to offer the notifications, which need an access that is off at first. */
    var offerNotices by mutableStateOf(!noticeRepo.hasAccess() && store.noticesAsked < NOTICE_ASKS)
        private set

    // Loading can come back before the constructor is through: whatever it sets has to stand above this.
    init {
        appRepo.onChange(::loadApps)
        loadApps()
        if (calendarGranted) calendarRepo.onChange(::loadCalendar)
        loadCalendar()
    }

    override fun onCleared() {
        appRepo.stop()
        calendarRepo.stop()
        podsRepo.stop()
        noticeRepo.pause()
    }

    // Apps

    private fun loadApps() {
        viewModelScope.launch {
            val list = withContext(Dispatchers.IO) { appRepo.load() }
            apps = list
            // An update may have brought a new icon.
            loadNotices(freshIcons = true)
            if (!store.dockSeeded && list.isNotEmpty()) {
                val seeded = withContext(Dispatchers.IO) { appRepo.defaultDock(list) }
                store.dockSeeded = true
                if (dock.pinned.isEmpty()) {
                    dock = seeded
                    store.dock = seeded
                }
            }
        }
    }

    fun launch(app: AppEntry) {
        if (!appRepo.launch(app)) return
        query = ""
        menuRow = null
        assigning = null
    }

    fun appOn(switch: Int, pos: SwitchPos): AppEntry? = dock[switch, pos]?.let(appsByKey::get)

    fun throwSwitch(switch: Int, pos: SwitchPos) {
        appOn(switch, pos)?.let(::launch)
    }

    fun assign(switch: Int, pos: SwitchPos) {
        val app = assigning ?: return
        dock = dock.assign(app.key, switch, pos)
        store.dock = dock
        assigning = null
    }

    fun showInfo(app: AppEntry) {
        menuRow = null
        appRepo.showInfo(app)
    }

    fun uninstall(app: AppEntry) {
        menuRow = null
        appRepo.uninstall(app)
    }

    /** Closes whatever is open. Returns false when there was nothing to close. */
    fun dismiss(): Boolean {
        when {
            assigning != null -> assigning = null
            menuRow != null -> menuRow = null
            editor != null -> editor = null
            query.isNotEmpty() -> query = ""
            waitingOpen -> waitingOpen = false
            else -> return false
        }
        return true
    }

    fun onHomePressed() {
        query = ""
        menuRow = null
        assigning = null
        editor = null
        waitingOpen = false
        waitingAll = false
        homeTick++
    }

    fun onResume() {
        today = clock()
        val home = getApplication<Application>().packageManager.resolveActivity(
            Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME),
            PackageManager.MATCH_DEFAULT_ONLY,
        )
        isDefaultHome = home?.activityInfo?.packageName == getApplication<Application>().packageName
        onCalendarPermission()
    }

    // AirPods

    /** Battery of the AirPods in use nearby, or null while there are none. */
    var pods by mutableStateOf<PodsBattery?>(null)
        private set

    /** Whether to offer the AirPods battery: only until its permission was asked for once. */
    var offerPods by mutableStateOf(podsRepo.supported && !podsRepo.hasPermission() && !store.podsAsked)
        private set

    fun onShown() {
        if (podsRepo.hasPermission()) offerPods = false
        podsRepo.start { pods = it }
        offerNotices = !noticeRepo.hasAccess() && store.noticesAsked < NOTICE_ASKS
        noticeRepo.start { loadNotices() }
    }

    fun onHidden() {
        podsRepo.pause()
        noticeRepo.pause()
        waitingOpen = false
        waitingAll = false
        hiddenTick++
    }

    fun onPodsPermission() {
        store.podsAsked = true
        offerPods = false
        onShown()
    }

    // Notifications

    fun iconOf(app: AppEntry): ImageBitmap? = icons[app.key]

    private fun loadNotices(freshIcons: Boolean = false) {
        viewModelScope.launch {
            // One after the other, so that the last count read is the one that stays.
            noticeLock.withLock {
                val counts = withContext(Dispatchers.IO) { noticeRepo.counts() }
                val known = if (freshIcons) emptyMap() else icons
                val missing = waitingApps(apps, counts).map { it.app }.filter { it.key !in known }
                val loaded = withContext(Dispatchers.IO) {
                    missing.mapNotNull { app -> appRepo.icon(app, ICON_PIXELS)?.let { app.key to it.asImageBitmap() } }
                }
                // The icons first, so that no app shows without one.
                icons = known + loaded
                notices = counts
                if (waiting.isEmpty()) waitingOpen = false
            }
        }
    }

    fun toggleWaiting() {
        waitingOpen = !waitingOpen && waiting.isNotEmpty()
    }

    fun showAllWaiting() {
        waitingAll = true
    }

    fun askForNotices() {
        store.noticesAsked++
        noticeRepo.askAccess()
    }

    // Calendar

    fun onCalendarPermission() {
        val granted = calendarRepo.hasPermission()
        if (granted && !calendarGranted) calendarRepo.onChange(::loadCalendar)
        calendarGranted = granted
        loadCalendar()
    }

    private fun loadCalendar() {
        if (!calendarRepo.hasPermission()) return
        val shown = month
        val range = monthCells(shown, firstDay)
        viewModelScope.launch {
            val hot = store.hotEvents
            val (cals, list) = withContext(Dispatchers.IO) {
                calendarRepo.calendars() to calendarRepo.events(range.first(), range.last(), hot)
            }
            if (shown == month) {
                calendars = cals.filter { it.writable }
                calendarColors = calendarColors(cals)
                events = list
            }
        }
    }

    fun shiftMonth(by: Long) {
        month = month.plusMonths(by)
        editor = null
        events = emptyList()
        loadCalendar()
    }

    fun goToday() {
        val now = YearMonth.from(today)
        if (now != month) shiftMonth(java.time.temporal.ChronoUnit.MONTHS.between(month, now))
    }

    private fun defaultCalendar(): Long {
        val last = store.lastCalendarId
        return (calendars.firstOrNull { it.id == last } ?: calendars.firstOrNull { it.primary } ?: calendars.firstOrNull())?.id ?: -1
    }

    /** A day or an event bar was tapped. With the card open the tap sets the active date instead. */
    fun pickDay(cell: Int, event: EventItem?) {
        val date = cells[cell]
        val cur = editor
        if (cur != null) {
            if (cur.datesLocked) return
            editor = when {
                cur.field == DateField.START ->
                    cur.copy(start = date, end = later(cur.end, date), field = DateField.END, pickingCalendar = false)
                date < cur.start -> cur.copy(start = date, pickingCalendar = false)
                else -> cur.copy(end = date, pickingCalendar = false)
            }
            return
        }
        editor = if (event != null && event.editable) {
            EditorState(cell, event, event.title, event.start, event.end, event.hot, event.calendarId)
        } else {
            EditorState(cell, null, "", date, date, false, defaultCalendar())
        }
    }

    fun edit(change: (EditorState) -> EditorState) {
        editor = editor?.let(change)
    }

    fun shiftDate(field: DateField, days: Long) = edit {
        if (it.datesLocked) return@edit it
        if (field == DateField.START) {
            val s = it.start.plusDays(days)
            it.copy(field = field, start = s, end = later(it.end, s))
        } else {
            val e = it.end.plusDays(days)
            it.copy(field = field, end = e, start = earlier(it.start, e))
        }
    }

    fun closeEditor() {
        editor = null
    }

    fun saveEditor() {
        val ed = editor ?: return
        val title = ed.title.trim().ifEmpty { "New event" }
        if (ed.event == null && ed.calendarId < 0) return
        editor = null
        viewModelScope.launch {
            val id = withContext(Dispatchers.IO) {
                if (ed.event == null) {
                    calendarRepo.insert(ed.calendarId, title, ed.start, ed.end)
                } else {
                    ed.event.eventId.takeIf { calendarRepo.update(ed.event, title, ed.start, ed.end) }
                }
            }
            if (id != null) {
                if (ed.event == null) store.lastCalendarId = ed.calendarId
                val hot = store.hotEvents
                store.hotEvents = if (ed.hot) hot + id else hot - id
            }
            loadCalendar()
        }
    }

    fun deleteEvent() {
        val ev = editor?.event ?: return
        editor = null
        viewModelScope.launch {
            val gone = withContext(Dispatchers.IO) { calendarRepo.delete(ev.eventId) }
            if (gone) store.hotEvents = store.hotEvents - ev.eventId
            loadCalendar()
        }
    }
}
