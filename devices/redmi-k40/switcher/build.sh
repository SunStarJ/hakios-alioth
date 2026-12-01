#!/bin/bash
# Build with the existing Android SDK only; no Gradle dependencies or network.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
SDK=${ANDROID_HOME:-$HOME/Library/Android/sdk}
BT=${ANDROID_BUILD_TOOLS:-$SDK/build-tools/35.0.1}
ANDROID_JAR=${ANDROID_JAR:-$SDK/platforms/android-35/android.jar}
JAVA_HOME=${JAVA_HOME:-/Applications/Android Studio.app/Contents/jbr/Contents/Home}
OUT="$ROOT/out/redmi-k40/switcher"
mkdir -p "$OUT/classes" "$OUT/dex"
"$JAVA_HOME/bin/javac" -source 8 -target 8 -Xlint:-options -classpath "$ANDROID_JAR" -d "$OUT/classes" \
    "$HERE"/src/com/hakios/switcher/*.java
"$JAVA_HOME/bin/jar" cf "$OUT/classes.jar" -C "$OUT/classes" .
JAVA_HOME="$JAVA_HOME" "$BT/d8" --lib "$ANDROID_JAR" --min-api 26 --output "$OUT/dex" "$OUT/classes.jar"
"$BT/aapt2" link -I "$ANDROID_JAR" --manifest "$HERE/AndroidManifest.xml" -o "$OUT/base.apk"
(cd "$OUT/dex" && zip -q "$OUT/base.apk" classes.dex)
"$BT/zipalign" -f 4 "$OUT/base.apk" "$OUT/aligned.apk"
if [ ! -f "$OUT/local-test.keystore" ]; then
    "$JAVA_HOME/bin/keytool" -genkeypair -keystore "$OUT/local-test.keystore" -storepass android \
        -keypass android -alias local-test -keyalg RSA -keysize 2048 -validity 3650 \
        -dname 'CN=HakiOS Local Test' > /dev/null
fi
JAVA_HOME="$JAVA_HOME" "$BT/apksigner" sign --ks "$OUT/local-test.keystore" --ks-key-alias local-test \
    --ks-pass pass:android --key-pass pass:android --out "$OUT/hakios-switcher.apk" "$OUT/aligned.apk"
JAVA_HOME="$JAVA_HOME" "$BT/apksigner" verify "$OUT/hakios-switcher.apk"
echo "$OUT/hakios-switcher.apk"
