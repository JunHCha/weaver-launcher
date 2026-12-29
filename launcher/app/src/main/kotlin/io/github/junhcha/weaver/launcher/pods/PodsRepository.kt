package io.github.junhcha.weaver.launcher.pods

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothA2dp
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.le.BluetoothLeScanner
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.ParcelUuid
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import java.util.concurrent.TimeUnit

/** What the launcher needs to show the AirPods battery. Tests swap in a fake. */
interface PodsSource {
    /** False on phones without Bluetooth LE, and before Android 12, where listening would need the location permission. */
    val supported: Boolean
    fun hasPermission(): Boolean

    /** Reports the battery of AirPods heard nearby, and null once they fall silent. */
    fun start(listener: (PodsBattery?) -> Unit)

    /** The launcher left the screen. */
    fun pause()
    fun stop()
}

/**
 * Listens to the status AirPods broadcast over Bluetooth LE. They do so whenever they are out of a closed case, also
 * while they play from another device such as a Mac, so being paired with this phone is enough. It listens only while
 * the launcher is on screen: there is no background work and no notification.
 */
@SuppressLint("MissingPermission", "InlinedApi") // start() does nothing without the permissions, and the rest runs only after it.
class PodsRepository(private val context: Context) : PodsSource {
    private val adapter = context.getSystemService(BluetoothManager::class.java)?.adapter
    private val handler = Handler(Looper.getMainLooper())
    private val end = Runnable(::stop)
    private val silence = Runnable { if (!connected) listener?.invoke(null) }

    private var listener: ((PodsBattery?) -> Unit)? = null
    private var headphones: BluetoothProfile? = null
    private var connected = false
    private var scanner: BluetoothLeScanner? = null
    private var nearest = NearestPods()
    private var heardAt = 0L

    override val supported: Boolean =
        Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && adapter != null &&
            context.packageManager.hasSystemFeature(PackageManager.FEATURE_BLUETOOTH_LE)

    override fun hasPermission(): Boolean = PERMISSIONS.all {
        context.checkSelfPermission(it) == PackageManager.PERMISSION_GRANTED
    }

    override fun start(listener: (PodsBattery?) -> Unit) {
        handler.removeCallbacks(end)
        if (this.listener != null || !supported || !hasPermission()) return
        this.listener = listener
        if (SystemClock.elapsedRealtime() - heardAt > STALE_MS) listener(null)
        // Bluetooth sends this under its own user id, which a receiver that is not exported would never hear.
        // Only the system can send it, and it is used as a nudge to look again, not for what it carries.
        val changes = IntentFilter(BluetoothA2dp.ACTION_CONNECTION_STATE_CHANGED)
        changes.addAction(BluetoothAdapter.ACTION_STATE_CHANGED)
        ContextCompat.registerReceiver(context, connection, changes, ContextCompat.RECEIVER_EXPORTED)
        adapter?.getProfileProxy(context, profile, BluetoothProfile.A2DP)
        refresh()
    }

    /** Stops a little later: Android refuses an app that starts scanning more than five times in 30 seconds. */
    override fun pause() {
        handler.removeCallbacks(end)
        handler.postDelayed(end, LINGER_MS)
    }

    override fun stop() {
        handler.removeCallbacks(end)
        handler.removeCallbacks(silence)
        if (listener == null) return
        listener = null
        stopScan()
        context.unregisterReceiver(connection)
        closeProfile()
    }

    private val connection = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) = refresh()
    }

    private val profile = object : BluetoothProfile.ServiceListener {
        override fun onServiceConnected(id: Int, proxy: BluetoothProfile) {
            headphones = proxy
            if (listener == null) closeProfile() else refresh()
        }

        override fun onServiceDisconnected(id: Int) {
            headphones = null
            refresh()
        }
    }

    private fun closeProfile() {
        headphones?.let { adapter?.closeProfileProxy(BluetoothProfile.A2DP, it) }
        headphones = null
    }

    private fun refresh() {
        if (listener == null) return
        connected = headphones?.connectedDevices.orEmpty().any(::isAirPods)
        // Nothing is bonded while Bluetooth is off.
        if (adapter?.bondedDevices.orEmpty().any(::isAirPods)) {
            startScan()
            waitForSilence()
        } else {
            stopScan()
            listener?.invoke(null)
        }
    }

    private fun waitForSilence() {
        handler.removeCallbacks(silence)
        handler.postDelayed(silence, SILENCE_MS)
    }

    private fun isAirPods(device: BluetoothDevice) = device.uuids.orEmpty().any { it in ServiceIds }

    private fun startScan() {
        if (scanner != null) return
        // Null while Bluetooth is off.
        val found = adapter?.bluetoothLeScanner ?: return
        // Compares the first two bytes only: the mask is zero after them.
        val mask = ByteArray(PodsMessageStart.size) { -1 }.copyOf(PODS_MESSAGE_SIZE)
        val filter = ScanFilter.Builder().setManufacturerData(APPLE_COMPANY_ID, PodsMessageStart.copyOf(PODS_MESSAGE_SIZE), mask).build()
        // Results have to come in batches: a scan that reports each one at once, in balanced mode, heard nothing in
        // twelve minutes on a Galaxy Z Fold while AndroPods, set up like this, heard the same AirPods throughout.
        val settings = ScanSettings.Builder()
            .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
            .setReportDelay(BATCH_MS)
            .build()
        try {
            found.startScan(listOf(filter), settings, broadcasts)
            scanner = found
            log { "scan started, connected=$connected" }
        } catch (_: IllegalStateException) {
            // Bluetooth was switched off in between.
        }
    }

    private fun stopScan() {
        try {
            scanner?.stopScan(broadcasts)
        } catch (_: IllegalStateException) {
        }
        scanner = null
        nearest = NearestPods()
    }

    private val broadcasts = object : ScanCallback() {
        override fun onBatchScanResults(results: List<ScanResult>) = results.sortedBy { it.timestampNanos }.forEach(::heard)

        override fun onScanResult(callbackType: Int, result: ScanResult) = heard(result)

        override fun onScanFailed(errorCode: Int) {
            log { "scan failed: $errorCode" }
            scanner = null
        }
    }

    private fun heard(result: ScanResult) {
        val battery = result.scanRecord?.getManufacturerSpecificData(APPLE_COMPANY_ID)?.let(::decodePods)
        val at = TimeUnit.NANOSECONDS.toMillis(result.timestampNanos)
        val mine = battery != null && nearest.hear(result.device.address, result.rssi, at, connected)
        log { "heard rssi=${result.rssi} connected=$connected shown=$mine $battery" }
        if (!mine) return
        heardAt = at
        waitForSilence()
        listener?.invoke(battery)
    }

    /** Silent unless turned on for a phone with `adb shell setprop log.tag.WeaverPods DEBUG`. */
    private inline fun log(message: () -> String) {
        if (Log.isLoggable(TAG, Log.DEBUG)) Log.d(TAG, message())
    }

    companion object {
        private const val TAG = "WeaverPods"

        val PERMISSIONS = arrayOf(Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.BLUETOOTH_CONNECT)

        /** Services that AirPods list and ordinary headphones do not. */
        private val ServiceIds = setOf(
            ParcelUuid.fromString("74ec2172-0bad-4d01-8f77-997b2be0722a"),
            ParcelUuid.fromString("2a72e02b-7b99-778f-014d-ad0b7221ec74"),
        )
        private const val LINGER_MS = 10_000L

        /** Android raises this to its own minimum, about five seconds. */
        private const val BATCH_MS = 1_000L

        /** AirPods that are not connected here and were not heard for this long are back in their case, or gone. */
        private const val SILENCE_MS = 30_000L

        /** A reading older than this is not shown again while waiting for a new one. */
        private const val STALE_MS = 10 * 60_000L
    }
}
