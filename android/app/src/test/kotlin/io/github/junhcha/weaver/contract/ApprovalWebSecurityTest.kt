package io.github.junhcha.weaver.contract

import android.net.Uri
import android.webkit.WebView
import androidx.test.core.app.ApplicationProvider
import android.content.Context
import io.github.junhcha.weaver.ui.configureApprovalWebSettings
import io.github.junhcha.weaver.ui.approvalAssetAllowed
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/** The WebView can load only bundled panel files from its exact HTTPS origin. */
@RunWith(RobolectricTestRunner::class)
class ApprovalWebSecurityTest {
    @Test fun bundled_entry_is_allowed() = assertTrue(approvalAssetAllowed(Uri.parse("https://appassets.androidplatform.net/assets/approvals/index.html")))
    @Test fun external_navigation_is_blocked() = assertFalse(approvalAssetAllowed(Uri.parse("https://example.com/assets/approvals/index.html")))
    @Test fun file_access_is_blocked() = assertFalse(approvalAssetAllowed(Uri.parse("file:///android_asset/approvals/index.html")))
    @Test fun content_provider_access_is_blocked() = assertFalse(approvalAssetAllowed(Uri.parse("content://private/approvals/index.html")))
    @Test fun other_apk_assets_are_not_exposed() = assertFalse(approvalAssetAllowed(Uri.parse("https://appassets.androidplatform.net/assets/private.json")))
    @Test fun encoded_traversal_is_not_a_bundled_resource() = assertFalse(approvalAssetAllowed(Uri.parse("https://appassets.androidplatform.net/assets/approvals/%2e%2e/private.json")))
    @Suppress("DEPRECATION")
    @Test fun file_urls_cannot_access_files_or_other_origins() {
        val webView = WebView(ApplicationProvider.getApplicationContext<Context>())
        val settings = configureApprovalWebSettings(webView.settings)
        assertFalse(settings.allowFileAccessFromFileURLs)
        assertFalse(settings.allowUniversalAccessFromFileURLs)
        webView.destroy()
    }

}
