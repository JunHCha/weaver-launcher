package io.github.junhcha.weaver.launcher

import android.app.role.RoleManager
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import io.github.junhcha.weaver.launcher.theme.WeaverTheme
import io.github.junhcha.weaver.launcher.ui.Home

class MainActivity : ComponentActivity() {
    private val vm: LauncherViewModel by viewModels()
    private val homeRole = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { vm.onResume() }

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        setContent {
            WeaverTheme {
                Home(vm, onSetAsHome = ::askToBeHome)
            }
        }
    }

    override fun onStart() {
        super.onStart()
        vm.onShown()
    }

    override fun onStop() {
        super.onStop()
        vm.onHidden()
    }

    override fun onResume() {
        super.onResume()
        vm.onResume()
    }

    /** Home was pressed. When the launcher is already in front this returns it to its resting state. */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (intent.hasCategory(Intent.CATEGORY_HOME) && hasWindowFocus()) vm.onHomePressed()
    }

    private fun askToBeHome() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val roles = getSystemService(RoleManager::class.java)
                if (roles.isRoleAvailable(RoleManager.ROLE_HOME) && !roles.isRoleHeld(RoleManager.ROLE_HOME)) {
                    homeRole.launch(roles.createRequestRoleIntent(RoleManager.ROLE_HOME))
                    return
                }
            }
            startActivity(Intent(Settings.ACTION_HOME_SETTINGS))
        } catch (_: Exception) {
        }
    }
}
