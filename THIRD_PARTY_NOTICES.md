# Mitgelieferte Fremdsoftware / Third-Party Notices

Die Release-Versionen von Video-Dubletten (DMG) enthalten folgende eigenständige Programme und Bibliotheken. Sie werden unverändert mitgeliefert und von Video-Dubletten als separate Programme aufgerufen bzw. als Python-Bibliothek geladen. Für sie gelten ihre eigenen Lizenzen.

## FFmpeg / FFprobe
- Projekt: https://ffmpeg.org
- Lizenz: GNU LGPL 2.1 oder später bzw. GNU GPL 2 oder später, je nach Build-Konfiguration (siehe `ffmpeg -L` und `ffmpeg -buildconf`)
- Binärdateien: statische Release-Builds von Martin Riedls FFmpeg Build Server, https://ffmpeg.martin-riedl.de
- Quellcode: https://ffmpeg.org/download.html (Release-Tarballs) sowie die Build-Skripte unter https://ffmpeg.martin-riedl.de
- In der App: `Video-Dubletten.app/Contents/Resources/bin/ffmpeg` und `…/ffprobe`

## Python
- Projekt: https://www.python.org
- Lizenz: Python Software Foundation License (PSF-2.0), https://docs.python.org/3/license.html
- Binärdateien: python-build-standalone, https://github.com/astral-sh/python-build-standalone
- In der App: `Video-Dubletten.app/Contents/Resources/python/` (Lizenztexte unter `python/lib/python3.*/LICENSE.txt`)

## NumPy
- Projekt: https://numpy.org
- Lizenz: BSD-3-Clause; die Wheels enthalten weitere Bibliotheken (u. a. OpenBLAS, BSD-3-Clause, und ggf. die GCC-Laufzeit, GPL-3.0 mit Runtime-Library-Exception)
- Lizenztexte in der App unter `python/lib/python3.*/site-packages/numpy-*.dist-info/`

---

Build-Information:
