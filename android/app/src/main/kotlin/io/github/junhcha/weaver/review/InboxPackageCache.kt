package io.github.junhcha.weaver.review

import io.github.junhcha.weaver.courier.CourierEntry
import io.github.junhcha.weaver.courier.CourierFolder
import io.github.junhcha.weaver.courier.CourierRules
import io.github.junhcha.weaver.inbox.InboxDatabase
import io.github.junhcha.weaver.schema.ReviewPackage

/** Access is serialized by CourierRuntime.lock; unreadable items are retried independently. */
internal class InboxPackageCache {
    private data class Key(val storage: String, val route: String, val revision: Long, val entries: List<CourierEntry>)
    private data class Cached(val key: Key, val value: ReviewPackage)
    private val cached = mutableMapOf<String, Cached>()

    fun open(folder: CourierFolder, store: ReviewStore, items: List<InboxDatabase.ReviewItem>, storage: String): Map<String, ReviewPackage?> {
        cached.keys.retainAll(items.map { it.packageId }.toSet())
        if (items.isEmpty()) return emptyMap()
        val entries = folder.list("proposals")
        val byId = entries.mapNotNull { entry ->
            CourierRules.revision.matchEntire(entry.name)?.groupValues?.get(1)?.let { it to entry }
        }.groupBy({ it.first }, { it.second })
        return items.associate { item ->
            val key = Key(storage, folder.identity, item.revision, byId[item.packageId].orEmpty().sortedBy { it.name })
            val value = cached[item.packageId]?.takeIf { it.key == key }?.value ?: runCatching {
                store.latest(folder, item.packageId, key.entries).also {
                    check(it.revision >= item.revision) { "최신 revision의 동기화를 기다리세요" }
                }
            }.getOrNull()?.also { cached[item.packageId] = Cached(key, it) }
            if (value == null) cached.remove(item.packageId)
            item.packageId to value
        }
    }
}
