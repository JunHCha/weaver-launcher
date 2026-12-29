package io.github.junhcha.weaver.launcher.pods

/** One bud, the case, or a whole headset. AirPods broadcast their charge in steps of ten percent. */
data class PodCharge(val percent: Int, val charging: Boolean) {
    val low: Boolean get() = percent <= 20 && !charging
}

/**
 * The charge of a pair of AirPods. A part that does not report is null: the case only does while a bud sits in it.
 * AirPods Max are one piece and fill [whole] alone.
 */
data class PodsBattery(
    val left: PodCharge? = null,
    val right: PodCharge? = null,
    val case: PodCharge? = null,
    val whole: PodCharge? = null,
)

const val APPLE_COMPANY_ID = 76

/** Message type and length that open the status AirPods broadcast, and its size with those two bytes. */
val PodsMessageStart = byteArrayOf(0x07, 0x19)
const val PODS_MESSAGE_SIZE = 27

private const val STATUS_PREFIX = 0x01
private val OnePiece = setOf(0x0A20, 0x1F20)

/**
 * Reads the Apple manufacturer data of a Bluetooth LE broadcast, or returns null when it is not an AirPods status.
 *
 * Apple does not document the format. As worked out by others: byte 3-4 is the model, bit 5 of byte 5 is set when the
 * left bud is the one talking, byte 6 has a bud in each half (the talking one low), and byte 7 has the charging bits
 * high (talking bud, other bud, case) and the case low. A level is 0-10; 15 means not reporting.
 */
fun decodePods(data: ByteArray): PodsBattery? {
    if (data.size != PODS_MESSAGE_SIZE || data[0] != PodsMessageStart[0] || data[1] != PodsMessageStart[1]) return null
    // The same message type also carries frames in another, unreadable layout.
    if (data[2].toInt() != STATUS_PREFIX) return null

    fun byte(i: Int) = data[i].toInt() and 0xFF
    val flags = byte(7) shr 4
    fun charge(level: Int, chargingBit: Int) =
        if (level <= 10) PodCharge(level * 10, flags and (1 shl chargingBit) != 0) else null

    val talking = charge(byte(6) and 0xF, 0)
    val other = charge(byte(6) shr 4, 1)
    val battery = if ((byte(3) shl 8 or byte(4)) in OnePiece) {
        PodsBattery(whole = talking)
    } else {
        val leftTalks = byte(5) and 0x20 != 0
        PodsBattery(
            left = if (leftTalks) talking else other,
            right = if (leftTalks) other else talking,
            case = charge(byte(7) and 0xF, 2),
        )
    }
    return battery.takeIf { it != PodsBattery() }
}

/**
 * Tells the wearer's own AirPods from others nearby. The broadcast does not say whose it is and its address keeps
 * changing, so the strongest signal of the last few seconds is taken to be the pair on this person.
 */
class NearestPods {
    private class Heard(val address: String, val rssi: Int, val at: Long)

    private val heard = ArrayDeque<Heard>()

    /**
     * Notes a broadcast heard at [at] milliseconds. True when it comes from the nearest pair and that is near enough.
     * Pairs that are not [connected] to this phone have to be closer, as they may well be a neighbor's.
     */
    fun hear(address: String, rssi: Int, at: Long, connected: Boolean): Boolean {
        heard.removeAll { at - it.at > WINDOW_MS }
        heard += Heard(address, rssi, at)
        val nearest = heard.maxBy { it.rssi }
        return nearest.address == address && nearest.rssi >= if (connected) CONNECTED_RSSI else NEARBY_RSSI
    }

    private companion object {
        const val WINDOW_MS = 10_000L
        const val CONNECTED_RSSI = -75
        const val NEARBY_RSSI = -62
    }
}
