<p align="center"><img src="macos/icon.svg" width="128" alt=""></p>

# Video-Dubletten

**Findet doppelte Videos auf dem Mac – auch wenn Dateiname, Auflösung, Format oder Länge verschieden sind.**

Video-Dubletten vergleicht nicht Dateinamen oder Prüfsummen, sondern den **Bildinhalt**. Es erkennt deshalb auch Kopien, die

- anders heißen,
- kleiner oder größer gerechnet wurden (z. B. 1080p und 480p),
- in einem anderen Format vorliegen (MP4, MKV, MOV, AVI …),
- gekürzt sind (Vor- oder Abspann fehlt),
- schwarze Balken haben.

<p align="center"><img src="docs/screenshots/ergebnis.png" width="820" alt="Ergebnisansicht: Dubletten-Gruppen mit Vorschaubildern, beste Version grün markiert"></p>

Für jede Gruppe schlägt die App die beste Version vor (höchste Auflösung, dann Länge und Bitrate). Die übrigen Kopien kannst du mit einem Klick in einen Sortier-Ordner verschieben – und jederzeit zurückholen. **Es wird nie etwas gelöscht.** Alles läuft lokal auf deinem Mac, es werden keine Daten verschickt.

## Download

👉 **[Neueste Version herunterladen](../../releases/latest)**

| Dein Mac | Datei |
|---|---|
| Mac mit Apple-Chip (M1, M2, M3, M4 …) | `Video-Dubletten-…-Apple-Chip.dmg` |
| Mac mit Intel-Prozessor | `Video-Dubletten-…-Intel.dmg` |

Welchen Mac du hast: Apple-Menü  → **Über diesen Mac**. Steht dort „Chip“, nimm die Apple-Chip-Version; steht dort „Prozessor … Intel“, die Intel-Version.

Voraussetzung: macOS 11 (Big Sur) oder neuer. Es muss nichts zusätzlich installiert werden.

## Installation

> **Hinweis zum Download:** Chrome warnt bei neuen, (noch) nicht bei Apple signierten Mac-Programmen manchmal mit „Gefährlicher Download blockiert“. Das ist eine pauschale Vorsichtsmaßnahme. In dem Fall unter `chrome://downloads` beim Eintrag auf **„Gefährliche Datei herunterladen“** klicken – oder die Datei mit Safari laden.

1. DMG-Datei öffnen und **Video-Dubletten** auf **Programme** ziehen.
2. Video-Dubletten im Programme-Ordner doppelklicken.
3. Beim ersten Start meldet macOS, dass die App nicht überprüft werden kann. Das liegt daran, dass sie (noch) nicht bei Apple signiert ist – sie ist trotzdem sicher, der vollständige Quellcode liegt hier im Repository.
   - **„Fertig“** bzw. **„Abbrechen“** klicken,
   - **Systemeinstellungen → Datenschutz & Sicherheit** öffnen,
   - ganz unten bei „Video-Dubletten wurde blockiert“ auf **„Dennoch öffnen“** klicken und bestätigen.

   Das ist nur einmal nötig.

<details>
<summary>Alternative für Terminal-Nutzer</summary>

```
xattr -dr com.apple.quarantine /Applications/Video-Dubletten.app
```
</details>

## Benutzung

<p align="center"><img src="docs/screenshots/fortschritt.png" width="820" alt="Ordner wählen, Einstellungen und Fortschrittsbalken mit Restzeit"></p>

1. **＋ Ordner hinzufügen…** – einen oder mehrere Ordner mit Videos wählen. Externe Festplatten findest du unter **Externe Laufwerke…**.
2. **Dubletten suchen** – ein Fortschrittsbalken zeigt, wie weit die Analyse ist, und wie lange es noch dauert.
3. **Ergebnis prüfen** – jede Gruppe zeigt Vorschaubilder, Auflösung, Dauer und Größe. Grün = wird behalten, Orange = Dublette. Mit „Diese Version behalten“ wählst du eine andere Datei als Original, mit ▶︎ kannst du ein Video direkt abspielen.
4. **Auswahl verschieben nach…** – die angehakten Dubletten wandern in einen Ordner deiner Wahl (je Gruppe ein Unterordner). **↶ Rückgängig** holt sie zurück.
   Ein Fortschrittsbalken zeigt, wie weit das Verschieben ist. Danach bleibt ein **Bericht** stehen: wie viele Dateien verschoben wurden, welche nicht und warum (z. B. schreibgeschütztes NTFS-Laufwerk, fehlende Berechtigung, Ziel voll). Jede Datei wird nach dem Verschieben geprüft. In der Ergebnisliste steht bei jeder Datei „✓ verschoben“ (mit neuem Ort), „✗ nicht verschoben“ oder „nicht gefunden“. „Alle Dubletten auswählen“ gilt für **alle** Gruppen, auch die noch nicht angezeigten.

Tipps:

- Probiere es zuerst mit einem kleinen Ordner aus.
- Die erste Analyse einer großen Sammlung kann Stunden dauern – am besten über Nacht laufen lassen. Bricht sie ab, macht der nächste Lauf dort weiter; bereits analysierte Videos werden nicht neu eingelesen.
- **Strenge** in den Einstellungen höher stellen, wenn Videos fälschlich als Dubletten erkannt werden (z. B. Serienfolgen mit gleichem Vorspann); niedriger, wenn Dubletten übersehen werden.
- **Schnellmodus**: deutlich schneller, findet aber nicht alle Dubletten.
- **Abbrechen** ist jederzeit möglich: Bereits analysierte Videos bleiben gespeichert, beim nächsten Suchen geht es dort weiter. (Wer danach den Schnellmodus umschaltet, startet die Analyse allerdings neu.)
- **Analyse-Stand** zeigt, wie viele Videos (gesamt und pro Ordner) schon analysiert sind. Mit **„Bisherige Dubletten anzeigen“** werden nach einem Abbruch nur die schon analysierten Videos verglichen – ein *vorläufiges* Ergebnis, mit dem man schon aufräumen kann.
- **↺ Zurücksetzen…** verwirft das Ergebnis oder setzt Ordnerliste und Einstellungen zurück. Wahlweise wird auch der Analyse-Zwischenspeicher gelöscht, dann werden alle Videos neu eingelesen.
- **Ausschnitte / Teile** (ein kurzer Clip steckt in einem längeren Video) werden nur angezeigt, nicht verschoben – das ist keine echte Kopie.

## Fragen

**Wo speichert die App ihre Daten?**
In `~/Library/Application Support/Video-Dubletten/` (Zwischenspeicher, Vorschaubilder, Einstellungen). Ein Protokoll liegt in `~/Library/Logs/Video-Dubletten.log`.

**Wie deinstalliere ich die App?**
App aus dem Programme-Ordner in den Papierkorb ziehen und den Ordner `~/Library/Application Support/Video-Dubletten/` löschen.

**Wie zuverlässig ist die Erkennung?**
Sehr gut bei umkodierten, verkleinerten oder gekürzten Kopien. Nicht erkannt werden gespiegelte oder stark zugeschnittene Videos. Prüfe die Vorschläge vor dem Verschieben – du kannst jede Datei abwählen.

## Haftungsausschluss

Die Software wird ohne jede Gewähr bereitgestellt (siehe [LICENSE](LICENSE)). Video-Dubletten löscht keine Dateien, sondern verschiebt sie nur und protokolliert jeden Schritt, sodass er rückgängig gemacht werden kann. Trotzdem gilt: **Lege vor dem Aufräumen wichtiger Sammlungen eine Sicherung an.**

---

## Für Entwickler

| Datei | Zweck |
|---|---|
| `video_dubletten.py` | Analyse, Vergleich, Bericht, Verschieben (auch als Kommandozeilen-Tool nutzbar) |
| `video_dubletten_app.py` | Oberfläche (lokaler Server auf 127.0.0.1 + Fenster) |
| `macos/` | Info.plist, Starter, App-Symbol |
| `build.sh` | Entwickler-Build: App ohne mitgeliefertes Python/ffmpeg (`./build.sh --install`) |
| `scripts/package_macos.sh` | Release-Build: eigenständige App inkl. Python, numpy, ffmpeg + DMG |
| `.github/workflows/release.yml` | baut bei jedem Tag `v*` beide DMGs (Intel + Apple-Chip) und veröffentlicht sie |

**Neue Version veröffentlichen:** Tag `vX.Y.Z` anlegen und pushen – GitHub Actions baut, testet und veröffentlicht automatisch.

**Kommandozeile** (benötigt Python 3.9+, numpy, ffmpeg im PATH):
```
python3 video_dubletten.py ~/Movies /Volumes/Archiv
python3 video_dubletten.py ~/Movies --verschieben ~/Dubletten --trocken
python3 video_dubletten.py --rueckgaengig ~/Dubletten/verschoben.csv
python3 video_dubletten.py --help
```

**Funktionsweise:** Aus jedem Video wird jede Sekunde ein Bild entnommen, schwarze Balken werden entfernt und ein 64-Bit-Perceptual-Hash (DCT) berechnet. Kandidatenpaare werden per Locality-Sensitive Hashing gefunden und dann genau verglichen: Zwei Videos gelten als Dublette, wenn sich mindestens 60 % ihrer Bilder gegenseitig entsprechen – oder wenn sie etwa gleich lang sind (±10 %) und eines zu mindestens 80 % im anderen steckt (z. B. dieselbe Aufnahme mit anderer Bitrate). Behalten wird die Version mit der höchsten Auflösung, bei gleicher Auflösung und Länge die mit der höheren Bitrate.

## Lizenz

MIT – siehe [LICENSE](LICENSE). Mitgelieferte Fremdsoftware (Python, NumPy, FFmpeg): siehe [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
