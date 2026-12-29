package io.github.junhcha.weaver.launcher.pods

import android.app.Application
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanRecord
import android.bluetooth.le.ScanResult
import android.content.pm.PackageManager
import android.os.Looper
import android.os.ParcelUuid
import android.os.SystemClock
import androidx.test.core.app.ApplicationProvider
import java.time.Duration
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.util.ReflectionHelpers
import org.robolectric.util.ReflectionHelpers.ClassParameter

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class PodsRepositoryTest {
    private val context = ApplicationProvider.getApplicationContext<Application>()
    private val adapter: BluetoothAdapter = context.getSystemService(BluetoothManager::class.java).adapter
    private val scanner get() = shadowOf(adapter.bluetoothLeScanner)
    private val airPods = device("00:11:22:33:44:55", "74ec2172-0bad-4d01-8f77-997b2be0722a")
    private val speaker = device("00:11:22:33:44:66", "0000110b-0000-1000-8000-00805f9b34fb")
    private val reports = ArrayList<PodsBattery?>()
    private lateinit var repo: PodsRepository

    private fun device(address: String, uuid: String): BluetoothDevice =
        adapter.getRemoteDevice(address).also { shadowOf(it).setUuids(arrayOf(ParcelUuid.fromString(uuid))) }

    @Before
    fun setUp() {
        shadowOf(context.packageManager).setSystemFeature(PackageManager.FEATURE_BLUETOOTH_LE, true)
        shadowOf(context).grantPermissions(*PodsRepository.PERMISSIONS)
        shadowOf(adapter).setEnabled(true)
        repo = PodsRepository(context)
    }

    private fun start(vararg bonded: BluetoothDevice) {
        shadowOf(adapter).setBondedDevices(bonded.toSet())
        repo.start(reports::add)
        shadowOf(Looper.getMainLooper()).idle()
    }

    /** One broadcast of AirPods Pro: left 80%, right 90%, case not reporting. */
    private fun broadcast(rssi: Int) {
        val status = byteArrayOf(0x07, 0x19, 0x01, 0x14, 0x20, 0x2B, 0x98.toByte(), 0x0F).copyOf(PODS_MESSAGE_SIZE)
        val bytes = byteArrayOf((status.size + 3).toByte(), 0xFF.toByte(), APPLE_COMPANY_ID.toByte(), 0) + status
        val record = ReflectionHelpers.callStaticMethod<ScanRecord>(
            ScanRecord::class.java, "parseFromBytes", ClassParameter.from(ByteArray::class.java, bytes),
        )
        val result = ScanResult(adapter.getRemoteDevice("66:55:44:33:22:11"), 0, 1, 0, 0, 0, rssi, 0, record, SystemClock.elapsedRealtimeNanos())
        scanner.scanCallbacks.forEach { it.onBatchScanResults(listOf(result)) }
    }

    private fun pass(seconds: Long) = shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(seconds))

    @Test
    fun `paired AirPods are read while they play from another device`() {
        start(airPods, speaker)
        // Without a report delay the phone this was built for delivers nothing.
        assertTrue(scanner.activeScans.single().scanSettings()!!.reportDelayMillis > 0)
        broadcast(rssi = -50)
        assertEquals(PodsBattery(left = PodCharge(80, false), right = PodCharge(90, false)), reports.last())

        // Back in the closed case they fall silent.
        pass(29)
        assertEquals(80, reports.last()?.left?.percent)
        pass(2)
        assertNull(reports.last())
    }

    @Test
    fun `without paired AirPods nothing is scanned`() {
        start(speaker)
        assertTrue(scanner.scanCallbacks.isEmpty())
        assertTrue(reports.all { it == null })
    }

    @Test
    fun `scanning outlasts a short trip away from home and then ends`() {
        start(airPods)
        val first: Set<ScanCallback> = scanner.scanCallbacks.toSet()
        repo.pause()
        pass(5)
        repo.start(reports::add)
        pass(20)
        assertEquals(first, scanner.scanCallbacks.toSet())
        repo.pause()
        pass(11)
        assertTrue(scanner.scanCallbacks.isEmpty())
    }
}
