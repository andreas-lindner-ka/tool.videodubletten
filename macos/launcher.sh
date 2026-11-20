#!/bin/bash
# Starter für Video-Dubletten.
# Release-Version: nutzt das mitgelieferte Python und ffmpeg aus dem App-Paket.
# Entwickler-Version (build.sh): sucht ein System-Python mit numpy und ffmpeg im PATH.
RES="$(cd "$(dirname "$0")/../Resources" && pwd)"
LOG="$HOME/Library/Logs/Video-Dubletten.log"
export PATH="$RES/bin:$HOME/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

meldung() {
  osascript -e "display dialog \"$1\" with title \"Video-Dubletten\" buttons {\"OK\"} default button 1 with icon caution"
}

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  meldung "ffmpeg/ffprobe wurden nicht gefunden.\n\nBitte die App neu von der Download-Seite laden."
  exit 1
fi

# 1) mitgeliefertes Python (Release-Build)
if [ -x "$RES/python/bin/python3" ]; then
  export PYTHONNOUSERSITE=1
  exec "$RES/python/bin/python3" "$RES/video_dubletten_app.py" >>"$LOG" 2>&1
fi

# 2) Entwickler-Build: System-Python mit numpy suchen
for PY in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [ -x "$PY" ] && "$PY" -c "import numpy" >/dev/null 2>&1; then
    exec "$PY" "$RES/video_dubletten_app.py" >>"$LOG" 2>&1
  fi
done
meldung "Python 3 mit numpy fehlt.\n\nBitte im Terminal ausführen:\n/usr/bin/python3 -m pip install --user numpy"
exit 1
