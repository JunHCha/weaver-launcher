package io.github.junhcha.weaver.launcher.apps

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.LauncherApps
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.drawable.AdaptiveIconDrawable
import android.graphics.drawable.Drawable
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.UserHandle
import android.os.UserManager
import android.provider.MediaStore
import androidx.core.graphics.createBitmap
import androidx.core.net.toUri
import io.github.junhcha.weaver.launcher.dock.Dock
import io.github.junhcha.weaver.launcher.dock.SwitchPos

/** What the launcher needs from the phone's app list. Tests swap in a fake. */
interface AppSource {
    fun load(): List<AppEntry>
    fun onChange(listener: () -> Unit)
    fun stop()
    fun launch(app: AppEntry): Boolean
    fun showInfo(app: AppEntry)
    fun uninstall(app: AppEntry)
    fun defaultDock(apps: List<AppEntry>): Dock

    /** The app's icon as a plain square, [size] pixels wide. Not for the main thread. */
    fun icon(app: AppEntry, size: Int): Bitmap?
}

/** Reads installed apps and performs the actions the launcher offers on them. */
class AppRepository(private val context: Context) : AppSource {
    private val launcherApps = context.getSystemService(LauncherApps::class.java)
    private val userManager = context.getSystemService(UserManager::class.java)
    private var callback: LauncherApps.Callback? = null

    override fun load(): List<AppEntry> {
        val out = ArrayList<AppEntry>()
        for (user in launcherApps.profiles) {
            val serial = userManager.getSerialNumberForUser(user)
            val activities = try {
                launcherApps.getActivityList(null, user)
            } catch (_: SecurityException) {
                emptyList()
            }
            for (info in activities) {
                val component = info.componentName
                if (component.packageName == context.packageName) continue
                val system = info.applicationInfo.flags and ApplicationInfo.FLAG_SYSTEM != 0
                val updated = info.applicationInfo.flags and ApplicationInfo.FLAG_UPDATED_SYSTEM_APP != 0
                out += AppEntry(
                    key = appKey(component.packageName, component.className, serial),
                    label = info.label?.toString()?.trim().orEmpty().ifEmpty { component.packageName },
                    packageName = component.packageName,
                    className = component.className,
                    userSerial = serial,
                    removable = !system || updated,
                )
            }
        }
        return out
    }

    override fun onChange(listener: () -> Unit) {
        stop()
        val cb = object : LauncherApps.Callback() {
            override fun onPackageRemoved(packageName: String?, user: UserHandle?) = listener()
            override fun onPackageAdded(packageName: String?, user: UserHandle?) = listener()
            override fun onPackageChanged(packageName: String?, user: UserHandle?) = listener()
            override fun onPackagesAvailable(packageNames: Array<out String>?, user: UserHandle?, replacing: Boolean) = listener()
            override fun onPackagesUnavailable(packageNames: Array<out String>?, user: UserHandle?, replacing: Boolean) = listener()
        }
        launcherApps.registerCallback(cb, Handler(Looper.getMainLooper()))
        callback = cb
    }

    override fun stop() {
        callback?.let(launcherApps::unregisterCallback)
        callback = null
    }

    private fun user(app: AppEntry): UserHandle? = userManager.getUserForSerialNumber(app.userSerial)

    /** Returns false when the app could not be started, for example right after it was removed. */
    override fun launch(app: AppEntry): Boolean {
        val user = user(app) ?: return false
        return try {
            launcherApps.startMainActivity(ComponentName(app.packageName, app.className), user, null, null)
            true
        } catch (_: Exception) {
            false
        }
    }

    override fun showInfo(app: AppEntry) {
        val user = user(app) ?: return
        try {
            launcherApps.startAppDetailsActivity(ComponentName(app.packageName, app.className), user, null, null)
        } catch (_: Exception) {
        }
    }

    /** Hands over to the system's own uninstall prompt, which asks the person to confirm. */
    override fun uninstall(app: AppEntry) {
        val intent = Intent(Intent.ACTION_DELETE, Uri.fromParts("package", app.packageName, null))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        user(app)?.let { intent.putExtra(Intent.EXTRA_USER, it) }
        try {
            context.startActivity(intent)
        } catch (_: Exception) {
        }
    }

    /** Without the phone's own mask, so every icon gets the same corners here. */
    override fun icon(app: AppEntry, size: Int): Bitmap? {
        val user = user(app) ?: return null
        return try {
            val component = ComponentName(app.packageName, app.className)
            val icon = launcherApps.getActivityList(app.packageName, user).firstOrNull { it.componentName == component }?.getIcon(0)
            icon?.let { squareIcon(it, size) }
        } catch (_: Exception) {
            null
        }
    }

    /** First-run switches: the phone's own dialer, messages, camera and browser on the tap position. */
    override fun defaultDock(apps: List<AppEntry>): Dock {
        val pm = context.packageManager
        val intents = listOf(
            0 to Intent(Intent.ACTION_DIAL),
            1 to Intent(Intent.ACTION_SENDTO, "smsto:".toUri()),
            3 to Intent(MediaStore.INTENT_ACTION_STILL_IMAGE_CAMERA),
            4 to Intent(Intent.ACTION_VIEW, "https://example.com".toUri()).addCategory(Intent.CATEGORY_BROWSABLE),
        )
        var dock = Dock()
        for ((switch, intent) in intents) {
            val pkg = pm.resolveActivity(intent, PackageManager.MATCH_DEFAULT_ONLY)?.activityInfo?.packageName ?: continue
            val app = apps.firstOrNull { it.packageName == pkg } ?: continue
            dock = dock.assign(app.key, switch, SwitchPos.TAP)
        }
        return dock
    }
}

/** Draws [icon] over the whole square. Layered icons fill it; older ones keep their own outline and stand on a light tile. */
internal fun squareIcon(icon: Drawable, size: Int): Bitmap {
    val bitmap = createBitmap(size, size)
    val canvas = Canvas(bitmap)
    if (icon is AdaptiveIconDrawable) {
        // The layers reach past what is shown, for the phone's moving effects.
        val past = (size * AdaptiveIconDrawable.getExtraInsetFraction()).toInt()
        for (layer in listOfNotNull(icon.background, icon.foreground)) {
            layer.setBounds(-past, -past, size + past, size + past)
            layer.draw(canvas)
        }
    } else {
        canvas.drawColor(Color.rgb(236, 236, 236))
        val inset = size / 10
        icon.setBounds(inset, inset, size - inset, size - inset)
        icon.draw(canvas)
    }
    return bitmap
}
