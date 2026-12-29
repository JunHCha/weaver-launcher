package io.github.junhcha.weaver.launcher.apps

import org.junit.Assert.assertEquals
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
        val list = buildAppList(listOf(app("카메라"), app("Zoom"), app("2048"), app("arc"), app("Bank"), app("가계부")), "")
        assertEquals(
            listOf("[A]", "arc", "[B]", "Bank", "[Z]", "Zoom", "[ㄱ]", "가계부", "[ㅋ]", "카메라", "[#]", "2048"),
            labels(list),
        )
        assertEquals(listOf("A", "B", "Z", "ㄱ", "ㅋ", "#"), list.sections.map { it.label })
        for (s in list.sections) assertTrue(list.rows[s.firstRow] is ListRow.Header)
    }

    @Test
    fun `search ignores case and spaces and puts names that start with the query first`() {
        val apps = listOf(app("Google Maps"), app("Maps Go"), app("Notes"))
        val list = buildAppList(apps, " MAP ")
        assertTrue(list.searching)
        assertEquals(listOf("[2 RESULTS]", "Maps Go", "Google Maps"), labels(list))
        assertEquals(listOf("[1 RESULT]", "Google Maps"), labels(buildAppList(apps, "glem")))
        assertEquals(listOf("[NO MATCHING APPS]"), labels(buildAppList(apps, "zzz")))
    }

    @Test
    fun `section lookup follows the scrolled row`() {
        val list = buildAppList(listOf(app("a1"), app("a2"), app("b1")), "")
        assertEquals(0, sectionAt(list.sections, 0))
        assertEquals(0, sectionAt(list.sections, 2))
        assertEquals(1, sectionAt(list.sections, 3))
        assertEquals(1, sectionAt(list.sections, 99))
    }
}
