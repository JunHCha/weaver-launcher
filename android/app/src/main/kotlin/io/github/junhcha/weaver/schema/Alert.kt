package io.github.junhcha.weaver.schema

import kotlinx.serialization.EncodeDefault
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/** PC → proposals/alert_<alert_id>.json. Mirrors schema/Alert.schema.json. */
@Serializable
data class Alert(
    @SerialName("schema_version") val schemaVersion: Int,
    @SerialName("alert_id") val alertId: String,
    @SerialName("package_id") val packageId: String,
    @SerialName("thread_id") val threadId: String,
    val message: String,
    @SerialName("created_at") val createdAt: String,
    @EncodeDefault(EncodeDefault.Mode.NEVER) @SerialName("subject_title") val subjectTitle: String? = null,
    @EncodeDefault(EncodeDefault.Mode.NEVER) @SerialName("subject_kind") val subjectKind: String? = null,
    @EncodeDefault(EncodeDefault.Mode.NEVER) @SerialName("wiki_path") val wikiPath: String? = null,
    @EncodeDefault(EncodeDefault.Mode.NEVER) val occurrences: Int = 1,
    @EncodeDefault(EncodeDefault.Mode.NEVER) @SerialName("last_at") val lastAt: String? = null,
    @EncodeDefault(EncodeDefault.Mode.NEVER) @SerialName("schedule_start") val scheduleStart: String? = null,
    @EncodeDefault(EncodeDefault.Mode.NEVER) @SerialName("schedule_previous") val schedulePrevious: String? = null,
) {
    init {
        Rules.schemaVersion(schemaVersion, REVIEW_SCHEMA_VERSION)
        Rules.prefixedId("alt", alertId, "alert_id")
        Rules.nonEmpty(packageId, "package_id")
        Rules.nonEmpty(threadId, "thread_id")
        Rules.nonEmpty(message, "message")
        Rules.timestamp(createdAt, "created_at")
        subjectTitle?.let { Rules.nonEmpty(it, "subject_title") }
        require(subjectKind == null || subjectKind in setOf("wiki_page", "schedule"))
        wikiPath?.let { path ->
            require(path.endsWith(".md") && !path.startsWith("/") && '\\' !in path && '\n' !in path && '\r' !in path &&
                path.split('/').none { it.isEmpty() || it.startsWith(".") }) { "unsafe wiki path" }
        }
        require(occurrences >= 1)
        lastAt?.let { Rules.timestamp(it, "last_at") }
        scheduleStart?.let { Rules.timestamp(it, "schedule_start") }
        schedulePrevious?.let { Rules.timestamp(it, "schedule_previous") }
    }
}
