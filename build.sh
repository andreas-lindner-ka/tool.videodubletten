#!/bin/bash
# Baut dist/Video-Dubletten.app aus den Quelldateien.
set -e
cd "$(dirname "$0")"
APP="dist/Video-Dubletten.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp macos/Info.plist "$APP/Contents/"
cp macos/AppIcon.icns "$APP/Contents/Resources/"
cp macos/launcher.sh "$APP/Contents/MacOS/Video-Dubletten"
chmod +x "$APP/Contents/MacOS/Video-Dubletten"
cp video_dubletten.py video_dubletten_app.py "$APP/Contents/Resources/"
echo "Fertig: $APP"
[ "$1" = "--install" ] && rm -rf "/Applications/Video-Dubletten.app" && cp -R "$APP" /Applications/ && touch /Applications/Video-Dubletten.app && echo "Installiert in /Applications"
exit 0
