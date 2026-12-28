#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
SDK_ROOT="${SDK_ROOT:-${APP_DIR}/../.android-sdk}"
export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home}"
export PATH="${JAVA_HOME}/bin:${PATH}"

BT_DIR="${SDK_ROOT}/build-tools/34.0.0"
ANDROID_JAR="${SDK_ROOT}/platforms/android-34/android.jar"
KEYSTORE="${APP_DIR}/debug.keystore"
BUILD_DIR="${APP_DIR}/build"
OUT_APK="${APP_DIR}/IS01EchoMuse.apk"

rm -rf "$BUILD_DIR"
mkdir -p "${BUILD_DIR}/classes" "${BUILD_DIR}/dex"

echo "[1/6] aapt2 link..."
"${BT_DIR}/aapt2" link \
  -I "$ANDROID_JAR" \
  --manifest "${APP_DIR}/AndroidManifest.xml" \
  --min-sdk-version 4 \
  --target-sdk-version 4 \
  -o "${BUILD_DIR}/unsigned.apk"

echo "[2/6] javac --release 8..."
javac --release 8 -cp "$ANDROID_JAR" \
  -d "${BUILD_DIR}/classes" \
  "${APP_DIR}/src/jp/local/is01muse/"*.java

echo "[3/6] d8 --min-api 1..."
"${BT_DIR}/d8" --min-api 1 \
  --lib "$ANDROID_JAR" \
  --output "${BUILD_DIR}/dex" \
  "${BUILD_DIR}/classes/jp/local/is01muse/"*.class

echo "[4/6] verifying DEX version (must be 035 for Android 1.6)..."
DEX_MAGIC="$(hexdump -n 8 -e '8/1 "%02x"' "${BUILD_DIR}/dex/classes.dex")"
echo "  DEX magic: ${DEX_MAGIC}"
if [ "$DEX_MAGIC" != "6465780a30333500" ]; then
  echo "ERROR: expected dex\\n035\\0 (6465780a30333500), got ${DEX_MAGIC}" >&2
  exit 1
fi

echo "[5/6] zip + zipalign..."
(cd "${BUILD_DIR}/dex" && zip -q "${BUILD_DIR}/unsigned.apk" classes.dex)
"${BT_DIR}/zipalign" -f 4 "${BUILD_DIR}/unsigned.apk" "${BUILD_DIR}/aligned.apk"

if [ ! -f "$KEYSTORE" ]; then
  echo "  generating debug keystore..."
  keytool -genkeypair \
    -keystore "$KEYSTORE" \
    -storepass android \
    -keypass android \
    -alias androiddebugkey \
    -keyalg RSA \
    -keysize 1024 \
    -sigalg SHA1withRSA \
    -validity 10000 \
    -dname "CN=IS01Muse,O=Local,C=JP" >/dev/null 2>&1
fi

echo "[6/6] apksigner (v1 only, min-sdk-version 4 for Android 1.6)..."
rm -f "$OUT_APK"
"${BT_DIR}/apksigner" sign \
  --ks "$KEYSTORE" \
  --ks-pass pass:android \
  --key-pass pass:android \
  --ks-key-alias androiddebugkey \
  --min-sdk-version 4 \
  --v1-signing-enabled true \
  --v2-signing-enabled false \
  --v3-signing-enabled false \
  --v4-signing-enabled false \
  --out "$OUT_APK" \
  "${BUILD_DIR}/aligned.apk"

ls -lh "$OUT_APK"
echo "BUILD SUCCESS: ${OUT_APK}"
