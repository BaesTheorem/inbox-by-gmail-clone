import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
    id("org.jetbrains.kotlin.plugin.serialization")
}

// Optional OAuth client baked into the APK. With it, the setup wizard offers a
// one-tap "sign in" path; without it, the wizard walks the user through making
// their own Google Cloud project. Never committed: see client.properties.example.
val clientProps = Properties().apply {
    val f = rootProject.file("client.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}

// Release signing. Without keystore.properties the release build falls back to
// the debug key, which still installs but changes fingerprint per machine.
val keystoreProps = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}

android {
    namespace = "com.baestheorem.inbox"
    compileSdk = 34

    // UnsubResolverTest exercises pure parsing that never calls into the framework,
    // but Bundling.kt/Mime.kt pull in android.util.Base64 at class level.
    testOptions { unitTests.isReturnDefaultValues = true }

    // shared/linkify.js ships as an asset: the reader inlines it so bare URLs in
    // a body become links. One copy serves the Mac, iOS and Android readers.
    sourceSets { getByName("main") { assets.srcDir("../../shared") } }

    defaultConfig {
        applicationId = "com.baestheorem.inbox"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "1.0"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        buildConfigField(
            "String", "EMBEDDED_CLIENT_ID",
            "\"" + (clientProps.getProperty("CLIENT_ID") ?: "") + "\""
        )
        buildConfigField(
            "String", "EMBEDDED_CLIENT_SECRET",
            "\"" + (clientProps.getProperty("CLIENT_SECRET") ?: "") + "\""
        )
        buildConfigField(
            "String", "EMBEDDED_CLIENT_OWNER",
            "\"" + (clientProps.getProperty("OWNER") ?: "") + "\""
        )
    }

    signingConfigs {
        if (keystoreProps.getProperty("storeFile") != null) {
            create("release") {
                storeFile = rootProject.file(keystoreProps.getProperty("storeFile"))
                storePassword = keystoreProps.getProperty("storePassword")
                keyAlias = keystoreProps.getProperty("keyAlias")
                keyPassword = keystoreProps.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
        }
        debug {
            applicationIdSuffix = ".debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
    packaging {
        resources.excludes += setOf("/META-INF/{AL2.0,LGPL2.1}")
    }
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2024.10.01")
    implementation(composeBom)
    androidTestImplementation(composeBom)

    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.8.7")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-graphics")
    implementation("androidx.compose.foundation:foundation")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.browser:browser:1.8.0")
    implementation("androidx.work:work-runtime-ktx:2.9.1")
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")

    testImplementation("junit:junit:4.13.2")
    androidTestImplementation("junit:junit:4.13.2")
    androidTestImplementation("androidx.test:runner:1.6.2")
    androidTestImplementation("androidx.test.ext:junit:1.2.1")
}
