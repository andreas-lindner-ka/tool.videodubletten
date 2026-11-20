#!/bin/bash
# Baut eine eigenständige Video-Dubletten.app (mit Python, numpy, ffmpeg) und ein DMG.
# Läuft auf einem Mac (lokal oder GitHub Actions), jeweils für dessen Architektur.
#
#   scripts/package_macos.sh [VERSION]
#
# Ergebnis: dist/Video-Dubletten-<VERSION>-<Intel|Apple-Chip>.dmg
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="${1:-dev}"
PY_VERSION="${PY_VERSION:-3.12}"
ARCH="$(uname -m)"                     # arm64 | x86_64
case "$ARCH" in
  arm64)  LABEL="Apple-Chip"; FF_ARCH="arm64"; NUMPY_PLATFORMS="--platform macosx_11_0_arm64" ;;
  x86_64) LABEL="Intel";      FF_ARCH="amd64"; NUMPY_PLATFORMS="--platform macosx_10_13_x86_64 --platform macosx_10_15_x86_64" ;;
  *) echo "Unbekannte Architektur: $ARCH"; exit 1 ;;
esac

APP="dist/Video-Dubletten.app"
RES="$APP/Contents/Resources"
WORK="dist/work-$ARCH"
rm -rf dist && mkdir -p "$WORK"

echo "==> Grundgerüst der App"
./build.sh
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString ${VERSION}" "$APP/Contents/Info.plist" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion ${VERSION}" "$APP/Contents/Info.plist" 2>/dev/null || true
cp LICENSE THIRD_PARTY_NOTICES.md "$RES/"

echo "==> Portables Python $PY_VERSION (python-build-standalone via uv)"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
UV_PYTHON_INSTALL_DIR="$PWD/$WORK/uvpy" uv python install "$PY_VERSION"
PY_ROOT="$(ls -d "$WORK"/uvpy/cpython-"$PY_VERSION"*/ | head -1)"
PY_ROOT="$(cd "$PY_ROOT" && pwd -P)"
echo "    $PY_ROOT"
cp -R "$PY_ROOT" "$RES/python"
PY="$RES/python/bin/python3"
rm -f "$RES"/python/lib/python3*/EXTERNALLY-MANAGED

echo "==> numpy (Wheel für ältere macOS-Versionen)"
SITE="$("$PY" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
"$PY" -m ensurepip --upgrade >/dev/null 2>&1 || true
# shellcheck disable=SC2086
"$PY" -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
      $NUMPY_PLATFORMS --target "$SITE" numpy
"$PY" -c "import numpy; print('    numpy', numpy.__version__)"

echo "==> Python verschlanken"
PYLIB="$(ls -d "$RES"/python/lib/python3.* | head -1)"
rm -rf "$PYLIB"/{test,idlelib,tkinter,turtledemo,ensurepip,lib2to3,pydoc_data} \
       "$PYLIB"/site-packages/pip "$PYLIB"/site-packages/pip-* \
       "$RES"/python/lib/{tcl,tk,itcl,thread}* "$RES"/python/lib/libtcl* "$RES"/python/lib/libtk* \
       "$RES"/python/share "$RES"/python/include 2>/dev/null || true
find "$RES/python" -name "__pycache__" -type d -prune -exec rm -rf {} +
find "$RES/python" -path "*numpy*" -type d -name tests -prune -exec rm -rf {} +

echo "==> ffmpeg + ffprobe (Martin Riedls Build-Server, Release, $FF_ARCH)"
mkdir -p "$RES/bin"
for tool in ffmpeg ffprobe; do
  curl -fsSL -o "$WORK/$tool.zip" "https://ffmpeg.martin-riedl.de/redirect/latest/macos/$FF_ARCH/release/$tool.zip"
  unzip -o -q "$WORK/$tool.zip" -d "$WORK/$tool"
  find "$WORK/$tool" -type f -name "$tool" -exec cp {} "$RES/bin/$tool" \;
  chmod +x "$RES/bin/$tool"
done
"$RES/bin/ffmpeg" -hide_banner -version | head -1
"$RES/bin/ffmpeg" -hide_banner -version | head -1 | sed 's/^/ffmpeg: /' >> "$RES/THIRD_PARTY_NOTICES.md"

echo "==> Selbsttest mit dem mitgelieferten Python + ffmpeg"
T="$WORK/selbsttest"; mkdir -p "$T/videos"
"$RES/bin/ffmpeg" -v error -f lavfi -i "mandelbrot=s=320x240:rate=25" -t 20 -pix_fmt yuv420p "$T/videos/original.mp4"
"$RES/bin/ffmpeg" -v error -ss 3 -i "$T/videos/original.mp4" -vf scale=160:120 "$T/videos/kopie_klein.mkv"
PATH="$RES/bin:$PATH" PYTHONNOUSERSITE=1 "$PY" "$RES/video_dubletten.py" "$T/videos" --min-mb 0 \
    --db "$T/t.db" --bericht "$T/b.html" --kein-html --ergebnis-json "$T/r.json" --jobs 2
"$PY" -c "
import json, sys
r = json.load(open('$T/r.json'))
assert len(r['groups']) == 1 and len(r['groups'][0]['files']) == 2, r
print('    Selbsttest OK: 1 Dubletten-Gruppe erkannt')"
rm -rf "$T"

echo "==> DMG"
STAGE="$WORK/dmg"; mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Programme"
cp docs/ERST-LESEN.txt "$STAGE/ERST LESEN.txt"
DMG="dist/Video-Dubletten-${VERSION}-${LABEL}.dmg"
hdiutil create -volname "Video-Dubletten" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null
rm -rf "$WORK"
du -sh "$APP" "$DMG"
echo "Fertig: $DMG"
