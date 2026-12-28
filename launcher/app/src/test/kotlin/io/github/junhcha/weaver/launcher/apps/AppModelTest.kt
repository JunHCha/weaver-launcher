package io.github.junhcha.weaver.launcher.apps

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AppModelTest {
    private fun app(label: String) = AppEntry(appKey("pkg.$label", "Main", 0), label, "pkg.$label", "Main", 0)

    private fun labels(list: AppList) = list.rows.map {
        when (it) {
            is ListRow.Header -> "[${it.title}]"
            is ListRow.App -> it.app.label
        }
    }

    @Test
    fun `letters cover latin, accents, hangul and the rest`() {
        assertEquals("A", sectionOf("apple"))
        assertEquals("E", sectionOf("Émile"))
        assertEquals("ㅋ", sectionOf("카카오톡"))
        assertEquals("ㄱ", sectionOf("까치"))
        assertEquals("ㅅ", sectionOf(" 삼성 노트"))
        assertEquals("#", sectionOf("1Password"))
        assertEquals("#", sectionOf(""))
    }

    @Test
    fun `list is latin, then hangul, then the rest`() {
        val list = buildAppList(listOf(app("카메라"), app("Zoom"), app("2048"), app("arc"), app("Bank"), app("가계부")), emptyList(), emptySet(), "")
        assertEquals(
            listOf("[A]", "arc", "[B]", "Bank", "[Z]", "Zoom", "[ㄱ]", "가계부", "[ㅋ]", "카메라", "[#]", "2048"),
            labels(list),
        )
        assertEquals(listOf("A", "B", "Z", "ㄱ", "ㅋ", "#"), list.sections.map { it.label })
        for (s in list.sections) assertTrue(list.rows[s.firstRow] is ListRow.Header)
    }

    @Test
    fun `recent leaves out apps on a switch and stops at five`() {
        val apps = ('a'..'h').map { app("$it") }
        val recent = apps.map { it.key }.reversed() + "gone/Main#0"
        val pinned = setOf(apps[7].key, apps[5].key)
        val list = buildAppList(apps, recent, pinned, "")
        assertEquals(listOf("[RECENT]", "g", "e", "d", "c", "b", "[A]"), labels(list).take(7))
        assertTrue(list.sections.first().recent)
        assertEquals(0, list.sections.first().firstRow)
        // Each app is still listed under its letter.
        assertEquals(apps.size + RECENT_LIMIT, list.rows.count { it is ListRow.App })
    }

    @Test
    fun `no recent section when history is empty or all pinned`() {
        val a = app("Alpha")
        assertFalse(buildAppList(listOf(a), listOf(a.key), setOf(a.key), "").sections.first().recent)
        assertEquals(listOf("[A]", "Alpha"), labels(buildAppList(listOf(a), emptyList(), emptySet(), "")))
    }

    @Test
    fun `search ignores case and spaces and puts names that start with the query first`() {
        val apps = listOf(app("Google Maps"), app("Maps Go"), app("Notes"))
        val list = buildAppList(apps, emptyList(), emptySet(), " MAP ")
        assertTrue(list.searching)
        assertEquals(listOf("[2 RESULTS]", "Maps Go", "Google Maps"), labels(list))
        assertEquals(listOf("[1 RESULT]", "Google Maps"), labels(buildAppList(apps, emptyList(), emptySet(), "glem")))
        assertEquals(listOf("[NO MATCHING APPS]"), labels(buildAppList(apps, emptyList(), emptySet(), "zzz")))
    }

    @Test
    fun `row ids are unique so an app can show under recent and under its letter`() {
        val a = app("Alpha")
        val list = buildAppList(listOf(a, app("Beta")), listOf(a.key), emptySet(), "")
        assertEquals(list.rows.size, list.rows.map { it.id }.toSet().size)
    }

    @Test
    fun `section lookup follows the scrolled row`() {
        val list = buildAppList(listOf(app("a1"), app("a2"), app("b1")), emptyList(), emptySet(), "")
        assertEquals(0, sectionAt(list.sections, 0))
        assertEquals(0, sectionAt(list.sections, 2))
        assertEquals(1, sectionAt(list.sections, 3))
        assertEquals(1, sectionAt(list.sections, 99))
    }

    @Test
    fun `launch history moves the app to the front without repeats`() {
        assertEquals(listOf("c", "a", "b"), pushRecent(listOf("a", "b", "c"), "c"))
        assertEquals(listOf("d", "a"), pushRecent(listOf("a", "b"), "d", cap = 2))
    }
}
