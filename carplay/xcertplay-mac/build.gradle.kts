plugins {
    kotlin("jvm") version "2.2.10"
    application
}

group = "jp.local.is01carplay"
version = "0.1.0"

repositories {
    mavenCentral()
}

dependencies {
    implementation("org.bouncycastle:bcprov-jdk18on:1.79")
    implementation("org.jmdns:jmdns:3.6.3")
    testImplementation("junit:junit:4.13.2")
}

kotlin {
    jvmToolchain(17)
}

application {
    mainClass.set("jp.local.is01carplay.MacCarPlayMainKt")
}

val diplaySharedSrc = file("../.vendor/diplay-src/DiPlay-0.2.23/shared/src/main/java")
val syncedDiplayDir = layout.buildDirectory.dir("generated/diplay-src")

val syncDiplayCore by tasks.registering(Sync::class) {
    from(diplaySharedSrc) {
        exclude(
            "com/shilapi/xcertplay/*.kt",
            "com/shilapi/xcertplay/adb/**",
            "com/shilapi/xcertplay/glance/**",
            "com/shilapi/xcertplay/hud/**",
            "com/shilapi/xcertplay/location/**",
            "com/shilapi/xcertplay/media/**",
            "com/shilapi/xcertplay/network/**",
            "com/shilapi/xcertplay/orchestration/**",
            "com/shilapi/xcertplay/shared/**",
            "com/shilapi/xcertplay/telecom/**",
            "org/concentus/**",
            "com/shilapi/xcertplay/compat/AudioFocusRequestCompat.kt",
            "com/shilapi/xcertplay/compat/HiddenApiExemptions.kt",
            "com/shilapi/xcertplay/compat/PlatformCompat.kt",
            "com/shilapi/xcertplay/mfi/MfiDeviceScanner.kt",
            "com/shilapi/xcertplay/mfi/RemoteMfiAuthenticationClient.kt",
            "com/shilapi/xcertplay/mfi/MfiSelfCheck.kt",
            "com/shilapi/xcertplay/mfi/LocalMfiProbe.kt",
            "com/shilapi/xcertplay/airplay/CarPlayMediaButton.kt",
            "com/shilapi/xcertplay/airplay/ClusterBackgroundSettings.kt",
            "com/shilapi/xcertplay/airplay/ClusterPlayerSettings.kt",
            "com/shilapi/xcertplay/airplay/ClusterSpeedometerArtworkSettings.kt",
            "com/shilapi/xcertplay/airplay/ClusterSpeedometerOverlay.kt",
            "com/shilapi/xcertplay/airplay/ClusterTurnCardOverlay.kt",
            "com/shilapi/xcertplay/transport/Bluetooth*.kt",
            "com/shilapi/xcertplay/transport/Ch341*.kt",
            "com/shilapi/xcertplay/transport/Ethernet*.kt",
            "com/shilapi/xcertplay/transport/Iap2UsbMuxHost.kt",
            "com/shilapi/xcertplay/transport/Iap2WirelessControlClient.kt",
            "com/shilapi/xcertplay/transport/Iphone*.kt",
            "com/shilapi/xcertplay/transport/Linux*.kt",
            "com/shilapi/xcertplay/transport/Lockdown*.kt",
            "com/shilapi/xcertplay/transport/Ncm*.kt",
            "com/shilapi/xcertplay/transport/Ntb16*.kt",
            "com/shilapi/xcertplay/transport/Tls*.kt",
            "com/shilapi/xcertplay/transport/Usb*.kt"
        )
    }
    into(syncedDiplayDir)
}

sourceSets {
    main {
        java.srcDir("src/main/java")
        kotlin.srcDir("src/main/kotlin")
        kotlin.srcDir(syncDiplayCore)
    }
}
