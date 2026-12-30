plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
}

android {
    namespace = "io.github.junhcha.weaver.launcher"
    compileSdk = 36

    defaultConfig {
        applicationId = "io.github.junhcha.weaver.launcher"
        minSdk = 26
        targetSdk = 36
        versionCode = 2
        versionName = "0.2.0"
    }

    buildTypes {
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
        release {
            // No signing config: release signing material is never kept in the repository.
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        compose = true
    }

    testOptions {
        unitTests {
            isIncludeAndroidResources = true
            all { test ->
                // Robolectric's SDK 36 sandbox touches FileDescriptor internals via SharedSecrets.
                test.jvmArgs("--add-exports=java.base/jdk.internal.access=ALL-UNNAMED")
                test.systemProperty("robolectric.pixelCopyRenderMode", "hardware")
                // Optional: -Dweaver.screenshotDir=<dir> makes the screen tests save a PNG of each screen they set up.
                providers.systemProperty("weaver.screenshotDir").orNull?.let {
                    test.systemProperty("weaver.screenshotDir", it)
                    test.outputs.upToDateWhen { false }
                }
            }
        }
    }

    lint {
        warningsAsErrors = false
        abortOnError = true
        checkDependencies = true
    }
}

dependencies {
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.lifecycle.viewmodel.compose)
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.foundation)

    testImplementation(libs.junit)
    testImplementation(libs.robolectric)
    testImplementation(platform(libs.androidx.compose.bom))
    testImplementation(libs.androidx.compose.ui.test.junit4)
}
