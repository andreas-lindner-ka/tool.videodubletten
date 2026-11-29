#!/usr/bin/env python3
"""
video_dubletten.py – findet inhaltliche Video-Dubletten

Vergleicht Videos über ihren Bildinhalt (Perceptual Hashes von Einzelbildern),
nicht über Dateiname oder Prüfsumme. Erkennt daher auch Kopien mit
  * anderem Dateinamen,
  * anderer Auflösung / Bitrate / Codec / Container,
  * abweichender Länge (Vor-/Abspann abgeschnitten, Werbung, Trailer davor),
  * schwarzen Balken (Letterbox/Pillarbox).

Benötigt: Python 3.8+, numpy, ffmpeg + ffprobe im PATH.
  macOS:  siehe README (ffmpeg von evermeet.cx, numpy per pip)

Beispiele:
  # 1) Analysieren + HTML-Bericht (ändert nichts an den Dateien)
  python3 video_dubletten.py ~/Movies /Volumes/Archiv/Videos

  # 2) Dubletten in einen Sortier-Ordner verschieben (erst Probelauf)
  python3 video_dubletten.py ~/Movies --verschieben ~/Dubletten --trocken
  python3 video_dubletten.py ~/Movies --verschieben ~/Dubletten

  # 3) Verschieben rückgängig machen
  python3 video_dubletten.py --rueckgaengig ~/Dubletten/verschoben.csv

Die Analyse wird in einer SQLite-Datei zwischengespeichert. Ein erneuter Lauf
(oder ein abgebrochener) analysiert nur neue bzw. geänderte Dateien.
"""

import argparse
import base64
import csv
import html
import json
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

try:
    import numpy as np
except ImportError:
    sys.exit("numpy fehlt:  pip3 install numpy")

VIDEO_EXT = {
    ".mp4", ".m4v", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".mpg",
    ".mpeg", ".ts", ".m2ts", ".mts", ".vob", ".3gp", ".divx", ".ogv", ".asf",
}
GRID = 64           # Rohbilder werden in 64x64 Graustufen geholt
HASH_SIZE = 32      # pHash auf 32x32, davon 8x8 DCT-Koeffizienten
DB_VERSION = 2
JSON_PROGRESS = False   # wird von der Oberfläche per --json-fortschritt aktiviert


def emit(**kw):
    """Maschinenlesbarer Fortschritt für die Mac-Oberfläche."""
    if JSON_PROGRESS:
        print("@@" + json.dumps(kw, ensure_ascii=False), flush=True)


# --------------------------------------------------------------------------
# Hashing
# --------------------------------------------------------------------------

def _dct_matrix(n):
    k = np.arange(n)
    m = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / (2 * n)) * np.sqrt(2.0 / n)
    m[0, :] = np.sqrt(1.0 / n)
    return m.astype(np.float32)


DCT = _dct_matrix(HASH_SIZE)


def _area_matrix(n_in, n_out):
    """Matrix für Flächen-Mittelwert-Skalierung n_in -> n_out."""
    m = np.zeros((n_out, n_in), dtype=np.float32)
    scale = n_in / n_out
    for i in range(n_out):
        a, b = i * scale, (i + 1) * scale
        for j in range(int(a), min(n_in, int(np.ceil(b)))):
            ov = min(b, j + 1) - max(a, j)
            if ov > 0:
                m[i, j] = ov
        m[i] /= m[i].sum()
    return m


def _crop_borders(f):
    """Schwarze Balken entfernen (Zeilen/Spalten, die durchgehend fast schwarz sind)."""
    rows = np.where(f.max(axis=1) > 24)[0]
    cols = np.where(f.max(axis=0) > 24)[0]
    if len(rows) < 12 or len(cols) < 12:
        return None
    return f[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]


def frames_to_hashes(raw):
    """raw: n*64*64 Graustufenbilder -> (hashes, indices, Bildanteil ohne Balken)"""
    n = len(raw) // (GRID * GRID)
    if n == 0:
        return np.zeros(0, np.uint64), np.zeros(0, np.int32), 1.0
    frames = np.frombuffer(raw[: n * GRID * GRID], np.uint8).reshape(n, GRID, GRID)
    hashes, idx, areas = [], [], []
    cache = {}
    for i in range(n):
        f = _crop_borders(frames[i].astype(np.float32))
        if f is None or f.std() < 8:      # schwarz / weiß / Blende -> nutzlos
            continue
        h, w = f.shape
        areas.append(h * w / (GRID * GRID))
        if (h, w) not in cache:
            cache[(h, w)] = (_area_matrix(h, HASH_SIZE), _area_matrix(w, HASH_SIZE))
        mh, mw = cache[(h, w)]
        s = mh @ f @ mw.T
        c = (DCT @ s @ DCT.T)[:8, :8].flatten()
        bits = c > np.median(c[1:])
        hashes.append(np.packbits(bits).view(">u8")[0])
        idx.append(i)
    area = float(np.median(areas)) if areas else 1.0
    return np.array(hashes, dtype=np.uint64), np.array(idx, dtype=np.int32), area


if hasattr(np, "bitwise_count"):
    def popcount(x):
        return np.bitwise_count(x)
else:
    _LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

    def popcount(x):
        return _LUT[x.view(np.uint8)].reshape(*x.shape, 8).sum(-1)


# --------------------------------------------------------------------------
# ffmpeg / ffprobe
# --------------------------------------------------------------------------

def probe(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
             "-show_streams", "-select_streams", "v:0", path],
            capture_output=True, timeout=120, check=True).stdout
        d = json.loads(out)
        s = (d.get("streams") or [{}])[0]
        fmt = d.get("format", {})
        dur = float(fmt.get("duration") or s.get("duration") or 0)
        return {
            "duration": dur,
            "width": int(s.get("width") or 0),
            "height": int(s.get("height") or 0),
            "codec": s.get("codec_name") or "?",
            "bitrate": int(fmt.get("bit_rate") or 0),
        }
    except Exception:
        return None


def check_hwaccel(name):
    """Hardware-Decoder nur nutzen, wenn dieses ffmpeg ihn kennt (statische Builds oft ohne)."""
    if not name:
        return ""
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-hwaccels"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return ""
    if name in out.split():
        return name
    print(f"Hinweis: ffmpeg unterstützt '{name}' nicht – Software-Dekodierung wird verwendet.")
    return ""


def analyse_file(path, fps, hwaccel, fast):
    """Läuft im Worker-Prozess."""
    t0 = time.time()
    meta = probe(path)
    if meta is None or meta["width"] == 0:
        return path, None, None, None, "kein Videostream / nicht lesbar"
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if hwaccel:
        cmd += ["-hwaccel", hwaccel]
    if fast:
        cmd += ["-skip_frame", "nokey"]
    cmd += ["-i", path, "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"fps={fps},scale={GRID}:{GRID}:flags=area,format=gray",
            "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=max(600, meta["duration"] * 2))
    except subprocess.TimeoutExpired:
        return path, meta, None, None, "Zeitüberschreitung"
    hashes, idx, area = frames_to_hashes(p.stdout)
    meta["area"] = round(area, 3)
    if len(hashes) == 0:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return path, meta, None, None, "keine verwertbaren Bilder " + (err[-1] if err else "")
    meta["secs"] = round(time.time() - t0, 1)
    return path, meta, hashes, idx, None


# --------------------------------------------------------------------------
# Datenbank (Cache)
# --------------------------------------------------------------------------

def open_db(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS videos(
        path TEXT PRIMARY KEY, size INTEGER, mtime REAL, params TEXT,
        meta TEXT, hashes BLOB, idx BLOB, error TEXT)""")
    return db


def params_key(args):
    return f"v{DB_VERSION}|fps={args.fps}|fast={int(args.schnell)}"


# --------------------------------------------------------------------------
# Dateien sammeln + analysieren
# --------------------------------------------------------------------------

def collect_files(folders, min_mb):
    files = []
    for folder in folders:
        folder = os.path.abspath(os.path.expanduser(folder))
        if os.path.isfile(folder):
            files.append(folder)
            continue
        for root, dirs, names in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for n in names:
                if n.startswith("._"):
                    continue
                if os.path.splitext(n)[1].lower() in VIDEO_EXT:
                    p = os.path.join(root, n)
                    try:
                        if os.path.getsize(p) >= min_mb * 1024 * 1024:
                            files.append(p)
                    except OSError:
                        pass
    return sorted(set(files))


def analysis_status(files, db, pk, folders):
    """Zählt, wie viele Videos mit den aktuellen Einstellungen schon analysiert sind.

    analysiert = fertig, fehler = nicht lesbar, offen = fehlt noch,
    andere = früher mit anderen Einstellungen (z. B. Schnellmodus) analysiert -> zählt als offen.
    """
    roots = [os.path.abspath(os.path.expanduser(f)) for f in folders]
    per = {r: {"ordner": r, "gesamt": 0, "analysiert": 0, "fehler": 0, "offen": 0} for r in roots}
    tot = {"gesamt": 0, "analysiert": 0, "fehler": 0, "offen": 0, "andere": 0}
    for p in files:
        try:
            st = os.stat(p)
        except OSError:
            continue
        row = db.execute("SELECT size, mtime, params, hashes IS NOT NULL, error FROM videos WHERE path=?",
                         (p,)).fetchone()
        same_file = row and row[0] == st.st_size and abs(row[1] - st.st_mtime) < 1
        if same_file and row[2] == pk:
            kind = "analysiert" if row[3] else "fehler"
        else:
            kind = "offen"
            if same_file:
                tot["andere"] += 1
        tot["gesamt"] += 1
        tot[kind] += 1
        for r in roots:
            if p == r or p.startswith(r.rstrip(os.sep) + os.sep):
                per[r]["gesamt"] += 1
                per[r][kind] += 1
                break
    tot["ordner"] = list(per.values())
    return tot


def fmt_time(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def fmt_size(b):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return f"{b:.1f} {unit}" if unit != "B" else f"{b} B"
        b /= 1024


def analyse_all(files, db, args):
    pk = params_key(args)
    todo = []
    for p in files:
        st = os.stat(p)
        row = db.execute("SELECT size, mtime, params FROM videos WHERE path=?", (p,)).fetchone()
        if not (row and row[0] == st.st_size and abs(row[1] - st.st_mtime) < 1 and row[2] == pk):
            todo.append(p)
    print(f"{len(files)} Videos gefunden, {len(files) - len(todo)} bereits analysiert, "
          f"{len(todo)} zu analysieren.")
    emit(phase="analyse", done=0, total=len(todo), found=len(files), cached=len(files) - len(todo))
    if not todo:
        return
    t0, done = time.time(), 0
    total_bytes = sum(os.path.getsize(p) for p in todo)
    done_bytes = 0
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        futs = {ex.submit(analyse_file, p, args.fps, args.hwaccel, args.schnell): p for p in todo}
        try:
            for fut in as_completed(futs):
                p = futs[fut]
                try:
                    path, meta, hashes, idx, err = fut.result()
                except Exception as e:
                    path, meta, hashes, idx, err = p, None, None, None, str(e)
                st = os.stat(path)
                db.execute("INSERT OR REPLACE INTO videos VALUES(?,?,?,?,?,?,?,?)", (
                    path, st.st_size, st.st_mtime, pk, json.dumps(meta) if meta else None,
                    hashes.tobytes() if hashes is not None else None,
                    idx.tobytes() if idx is not None else None, err))
                db.commit()
                done += 1
                done_bytes += st.st_size
                el = time.time() - t0
                eta = el / done_bytes * (total_bytes - done_bytes) if done_bytes else 0
                status = f"FEHLER: {err}" if err else f"{len(hashes)} Bilder"
                print(f"[{done}/{len(todo)}] {os.path.basename(path)[:60]} – {status}"
                      f"  (Rest ca. {fmt_time(eta)})", flush=True)
                emit(phase="analyse", done=done, total=len(todo), file=path, error=err,
                     eta=round(eta), bytes_done=done_bytes, bytes_total=total_bytes)
        except KeyboardInterrupt:
            print("\nAbgebrochen – bisherige Ergebnisse sind gespeichert.")
            ex.shutdown(cancel_futures=True)
            sys.exit(1)


# --------------------------------------------------------------------------
# Vergleich
# --------------------------------------------------------------------------

class Video:
    __slots__ = ("path", "size", "meta", "uh", "w", "total")

    def __init__(self, path, size, meta, hashes):
        self.path, self.size, self.meta = path, size, meta
        self.uh, cnt = np.unique(hashes, return_counts=True)
        self.w = cnt.astype(np.float64)
        self.total = self.w.sum()


def load_videos(db, files, pk):
    fs = set(files)
    vids = []
    for path, size, params, meta, hb in db.execute(
            "SELECT path, size, params, meta, hashes FROM videos WHERE hashes IS NOT NULL"):
        if path in fs and params == pk:
            vids.append(Video(path, size, json.loads(meta), np.frombuffer(hb, np.uint64)))
    return vids


def coverage(a, b, thr):
    """Anteil (zeitgewichtet) der Bilder von a, die in b ein ähnliches Bild haben."""
    matched = np.zeros(len(a.uh), bool)
    step = max(1, 4_000_000 // max(1, len(b.uh)))
    for s in range(0, len(a.uh), step):
        d = popcount(a.uh[s:s + step, None] ^ b.uh[None, :])
        matched[s:s + step] = d.min(axis=1) <= thr
    return float(a.w[matched].sum() / a.total)


def find_pairs(vids, args):
    # Kandidatensuche per LSH: 64-Bit-Hash in 4 Bänder à 16 Bit
    keys, owners = [], []
    for vi, v in enumerate(vids):
        for b in range(4):
            k = np.unique(((v.uh >> np.uint64(16 * b)) & np.uint64(0xFFFF)).astype(np.int64) + (b << 16))
            keys.append(k)
            owners.append(np.full(len(k), vi, np.int32))
    if not keys:
        return []
    keys, owners = np.concatenate(keys), np.concatenate(owners)
    order = np.argsort(keys, kind="stable")
    keys, owners = keys[order], owners[order]
    bounds = np.flatnonzero(np.diff(keys)) + 1
    starts = np.concatenate([[0], bounds])
    ends = np.concatenate([bounds, [len(keys)]])
    max_group = max(30, len(vids) // 50)   # sehr häufige Bilder (Logos, Intros) ignorieren
    shared = defaultdict(int)
    for s, e in zip(starts, ends):
        n = e - s
        if n < 2 or n > max_group:
            continue
        g = owners[s:e]
        for i in range(n):
            for j in range(i + 1, n):
                shared[(g[i], g[j])] += 1
    cands = [p for p, c in shared.items() if c >= 3]
    print(f"{len(cands)} Kandidatenpaare werden genau geprüft …")
    emit(phase="vergleich", done=0, total=len(cands))

    pairs = []
    for n, (i, j) in enumerate(cands, 1):
        a, b = vids[i], vids[j]
        ca = coverage(a, b, args.hamming)
        if ca < args.teil * 0.5 and coverage(b, a, args.hamming) < args.teil * 0.5:
            continue
        cb = coverage(b, a, args.hamming)
        pairs.append((i, j, ca, cb))
        if n % 200 == 0:
            print(f"  {n}/{len(cands)} geprüft", flush=True)
        if n % 20 == 0 or n == len(cands):
            emit(phase="vergleich", done=n, total=len(cands))
    return pairs


def group_pairs(vids, pairs, args):
    parent = list(range(len(vids)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def similar_length(i, j):
        """Laufzeiten weichen höchstens 10 % voneinander ab."""
        a, b = vids[i].meta["duration"], vids[j].meta["duration"]
        return a > 0 and b > 0 and min(a, b) / max(a, b) >= 0.9

    dup_pairs, part_pairs = [], []
    for i, j, ca, cb in pairs:
        if min(ca, cb) >= args.schwelle:
            dup_pairs.append((i, j, ca, cb, min(ca, cb)))
            parent[find(i)] = find(j)
        elif max(ca, cb) >= args.teil and similar_length(i, j):
            # gleich lang und eines steckt fast komplett im anderen
            # (z. B. gleiche Aufnahme, andere Bitrate) -> Dublette
            dup_pairs.append((i, j, ca, cb, max(ca, cb)))
            parent[find(i)] = find(j)
        elif max(ca, cb) >= args.teil:
            part_pairs.append((i, j, ca, cb))

    groups = defaultdict(list)
    for i, j, *_ in dup_pairs:
        groups[find(i)].append(i)
        groups[find(j)].append(j)
    sim = {}
    for i, j, ca, cb, s in dup_pairs:
        sim[(i, j)] = sim[(j, i)] = s

    def quality(i, max_dur):
        m = vids[i].meta
        px = m["width"] * m["height"] * m.get("area", 1.0)   # Pixel ohne schwarze Balken
        # Laufzeiten innerhalb 2 % gelten als gleich -> dann entscheidet die Bitrate
        dur = 1.0 if max_dur <= 0 or m["duration"] >= 0.98 * max_dur else m["duration"] / max_dur
        return (round(px, -3), dur, m["bitrate"], vids[i].size)

    result = []
    for members in groups.values():
        members = set(members)
        max_dur = max(vids[i].meta["duration"] for i in members)
        members = sorted(members, key=lambda i: quality(i, max_dur), reverse=True)
        keep = members[0]
        rows = []
        for i in members:
            s = 1.0 if i == keep else sim.get((i, keep))
            if s is None:  # nur indirekt verbunden
                s = max((sim.get((i, k), 0) for k in members if k != i), default=0)
            rows.append((i, s))
        waste = sum(vids[i].size for i in members[1:])
        result.append((waste, keep, rows))
    result.sort(key=lambda r: r[0], reverse=True)
    return result, part_pairs


# --------------------------------------------------------------------------
# Bericht
# --------------------------------------------------------------------------

def thumbnail(path, dur):
    t = max(0.0, dur * 0.3)
    try:
        p = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.1f}", "-i", path, "-frames:v", "1",
             "-vf", "scale=200:-2", "-q:v", "5", "-f", "mjpeg", "-"],
            capture_output=True, timeout=60)
        if p.stdout:
            return "data:image/jpeg;base64," + base64.b64encode(p.stdout).decode()
    except Exception:
        pass
    return ""


def write_reports(vids, groups, parts, args, stand=None):
    base = os.path.splitext(args.bericht)[0]
    # CSV
    with open(base + ".csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Gruppe", "Empfehlung", "Ähnlichkeit", "Pfad", "Auflösung", "Dauer",
                    "Größe_MB", "Codec", "Bitrate_kbps"])
        for g, (_, keep, rows) in enumerate(groups, 1):
            for i, s in rows:
                v, m = vids[i], vids[i].meta
                w.writerow([g, "behalten" if i == keep else "Dublette", f"{s:.0%}", v.path,
                            f"{m['width']}x{m['height']}", fmt_time(m["duration"]),
                            round(v.size / 2**20, 1), m["codec"], m["bitrate"] // 1000])

    if args.ergebnis_json:
        def info(i):
            v = vids[i]
            return {"path": v.path, "size": v.size, **v.meta}
        res = {
            "videos": len(vids),
            "groups": [{"waste": w, "keep": vids[k].path,
                        "files": [{**info(i), "sim": round(float(s), 3), "keep": bool(i == k)} for i, s in rows]}
                       for w, k, rows in groups],
            "parts": [{"a": info(i), "b": info(j), "ca": round(float(ca), 3), "cb": round(float(cb), 3)}
                      for i, j, ca, cb in parts],
            "csv": os.path.abspath(base + ".csv"),
            "stand": stand,
            "vorlaeufig": bool(stand and stand["offen"] > 0),
        }
        with open(args.ergebnis_json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
    if args.kein_html:
        print(f"\nTabelle: {os.path.abspath(base + '.csv')}")
        return

    # Vorschaubilder parallel holen
    emit(phase="bericht")
    need = {i for _, _, rows in groups for i, _ in rows} | {i for p in parts for i in p[:2]}
    thumbs = {}
    with ThreadPoolExecutor(max_workers=max(2, args.jobs)) as ex:
        futs = {ex.submit(thumbnail, vids[i].path, vids[i].meta["duration"]): i for i in need}
        for fut in as_completed(futs):
            thumbs[futs[fut]] = fut.result()

    def cell(i, extra=""):
        v, m = vids[i], vids[i].meta
        url = "file://" + v.path.replace("\\", "/").replace(" ", "%20").replace("#", "%23")
        return (f"<td><img src='{thumbs.get(i, '')}'></td>"
                f"<td><a href='{html.escape(url)}'>{html.escape(os.path.basename(v.path))}</a>"
                f"<div class='dir'>{html.escape(os.path.dirname(v.path))}</div>{extra}</td>"
                f"<td>{m['width']}×{m['height']}</td><td>{fmt_time(m['duration'])}</td>"
                f"<td>{fmt_size(v.size)}</td><td>{m['codec']}</td>"
                f"<td>{m['bitrate'] // 1000} kb/s</td>")

    waste_total = sum(g[0] for g in groups)
    out = [f"""<!DOCTYPE html><html lang="de"><meta charset="utf-8">
<title>Video-Dubletten</title><style>
body{{font:14px -apple-system,Segoe UI,sans-serif;margin:24px;color:#222;background:#fafafa}}
h2{{margin:28px 0 6px;font-size:16px}} table{{border-collapse:collapse;width:100%;background:#fff}}
td,th{{padding:6px 8px;border-bottom:1px solid #eee;vertical-align:middle;text-align:left}}
img{{width:160px;border-radius:4px;display:block}} .dir{{color:#888;font-size:12px;word-break:break-all}}
tr.keep{{background:#eef8ee}} tr.dup td:first-child{{border-left:4px solid #e0a020}}
tr.keep td:first-child{{border-left:4px solid #3a3}} .tag{{font-weight:600}}
.sum{{background:#fff;padding:12px 16px;border-radius:6px;display:inline-block}}
</style><h1>Video-Dubletten</h1>
<div class="sum">{len(vids)} Videos analysiert · <b>{len(groups)} Dubletten-Gruppen</b> ·
einsparbar: <b>{fmt_size(waste_total)}</b> · {len(parts)} Teil-/Ausschnitt-Beziehungen<br>
Grün = beste Version (höchste Auflösung, dann Länge, Bitrate). Orange = Dublette.</div>"""]
    if stand and stand["offen"]:
        out.append(f"<p style='color:#c80'><b>Vorläufiges Ergebnis:</b> {stand['offen']} von {stand['gesamt']} "
                   "Videos sind noch nicht analysiert. Weitere Dubletten können dazukommen.</p>")
    for g, (waste, keep, rows) in enumerate(groups, 1):
        out.append(f"<h2>Gruppe {g} · {len(rows)} Dateien · einsparbar {fmt_size(waste)}</h2><table>"
                   "<tr><th></th><th>Datei</th><th>Auflösung</th><th>Dauer</th><th>Größe</th>"
                   "<th>Codec</th><th>Bitrate</th><th>Ähnlichkeit</th></tr>")
        for i, s in rows:
            k = i == keep
            tag = "<span class='tag' style='color:#3a3'>behalten</span>" if k else \
                  "<span class='tag' style='color:#c80'>Dublette</span>"
            out.append(f"<tr class='{'keep' if k else 'dup'}'>{cell(i, tag)}"
                       f"<td>{'' if k else f'{s:.0%}'}</td></tr>")
        out.append("</table>")
    if parts:
        out.append("<h2>Teile / Ausschnitte (kürzeres Video steckt größtenteils im längeren)</h2><table>")
        for i, j, ca, cb in sorted(parts, key=lambda p: -max(p[2], p[3])):
            short, long_, c = (i, j, ca) if ca >= cb else (j, i, cb)
            out.append(f"<tr>{cell(short, f'<b>{c:.0%}</b> enthalten in ↓')}<td></td></tr>"
                       f"<tr style='border-bottom:3px solid #ccc'>{cell(long_)}<td></td></tr>")
        out.append("</table>")
    with open(args.bericht, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    print(f"\nBericht: {os.path.abspath(args.bericht)}\nTabelle: {os.path.abspath(base + '.csv')}")


# --------------------------------------------------------------------------
# Verschieben / Rückgängig
# --------------------------------------------------------------------------

def move_dupes(vids, groups, args):
    target = os.path.abspath(os.path.expanduser(args.verschieben))
    log_path = os.path.join(target, "verschoben.csv")
    moved = 0
    if not args.trocken:
        os.makedirs(target, exist_ok=True)
        new_log = not os.path.exists(log_path)
        log = open(log_path, "a", newline="", encoding="utf-8")
        lw = csv.writer(log, delimiter=";")
        if new_log:
            lw.writerow(["alt", "neu", "behalten_in_gruppe"])
    for g, (_, keep, rows) in enumerate(groups, 1):
        gdir = os.path.join(target, f"Gruppe_{g:04d}")
        for i, _ in rows:
            if i == keep:
                continue
            src = vids[i].path
            if not os.path.exists(src):
                continue
            dst = os.path.join(gdir, os.path.basename(src))
            n = 1
            while os.path.exists(dst):
                stem, ext = os.path.splitext(os.path.basename(src))
                dst = os.path.join(gdir, f"{stem}_{n}{ext}")
                n += 1
            print(("[Probelauf] " if args.trocken else "") + f"{src}\n   -> {dst}")
            if not args.trocken:
                os.makedirs(gdir, exist_ok=True)
                shutil.move(src, dst)
                lw.writerow([src, dst, vids[keep].path])
                log.flush()
            moved += 1
    if not args.trocken:
        log.close()
        print(f"\n{moved} Dateien verschoben. Protokoll: {log_path}")
    else:
        print(f"\nProbelauf: {moved} Dateien würden verschoben. Ohne --trocken ausführen.")


def undo(log_path):
    with open(log_path, encoding="utf-8") as f:
        rows = list(csv.reader(f, delimiter=";"))[1:]
    n = 0
    for old, new, _ in reversed(rows):
        if os.path.exists(new) and not os.path.exists(old):
            os.makedirs(os.path.dirname(old), exist_ok=True)
            shutil.move(new, old)
            n += 1
            print(f"{new}\n   -> {old}")
    print(f"\n{n} Dateien zurückverschoben.")


# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Findet inhaltliche Video-Dubletten (unabhängig von Name, Auflösung, Länge).",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("Beispiele:")[1])
    ap.add_argument("ordner", nargs="*", help="Ordner (oder Dateien) mit Videos")
    ap.add_argument("--fps", type=float, default=1.0,
                    help="Bilder pro Sekunde für den Vergleich (Standard 1 = jede Sekunde)")
    ap.add_argument("--schnell", action="store_true",
                    help="nur Keyframes dekodieren: viel schneller, etwas ungenauer")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2),
                    help="parallele Analysen (Standard: halbe CPU-Kerne)")
    ap.add_argument("--hwaccel", default="videotoolbox" if platform.system() == "Darwin" else "",
                    help="ffmpeg-Hardwaredecoder (macOS: videotoolbox, '' = aus)")
    ap.add_argument("--schwelle", type=float, default=0.6,
                    help="Mindest-Übereinstimmung in BEIDE Richtungen für Dublette (Standard 0.6)")
    ap.add_argument("--teil", type=float, default=0.8,
                    help="Übereinstimmung für 'Ausschnitt/Teil von' (Standard 0.8)")
    ap.add_argument("--hamming", type=int, default=10,
                    help="max. Bit-Abstand zweier Bild-Hashes (Standard 10 von 64)")
    ap.add_argument("--min-mb", type=float, default=1, help="kleinere Dateien ignorieren (MB)")
    ap.add_argument("--db", default="video_dubletten.db", help="Cache-Datei")
    ap.add_argument("--bericht", default="dubletten.html", help="HTML-Bericht")
    ap.add_argument("--verschieben", metavar="ZIEL",
                    help="Dubletten (nicht die beste Version) in ZIEL/Gruppe_NNNN/ verschieben")
    ap.add_argument("--trocken", action="store_true", help="nur anzeigen, nichts verschieben")
    ap.add_argument("--json-fortschritt", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--ergebnis-json", metavar="DATEI", help=argparse.SUPPRESS)
    ap.add_argument("--kein-html", action="store_true", help="keinen HTML-Bericht erzeugen")
    ap.add_argument("--ohne-analyse", action="store_true",
                    help="nichts neu analysieren, nur die bereits analysierten Videos vergleichen "
                         "(vorläufiges Ergebnis, z. B. nach einem Abbruch)")
    ap.add_argument("--stand", action="store_true",
                    help="nur anzeigen, wie viele Videos schon analysiert sind, dann beenden")
    ap.add_argument("--rueckgaengig", metavar="LOG", help="Verschieben anhand verschoben.csv rückgängig machen")
    args = ap.parse_args()
    # Abbrechen muss immer funktionieren – auch wenn das Programm mit ignoriertem
    # Ctrl+C-Signal gestartet wurde (z. B. aus einem Hintergrundprozess heraus).
    signal.signal(signal.SIGINT, signal.default_int_handler)
    global JSON_PROGRESS
    JSON_PROGRESS = args.json_fortschritt

    if args.rueckgaengig:
        return undo(args.rueckgaengig)
    if not args.ordner:
        ap.error("Bitte mindestens einen Ordner angeben.")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} nicht gefunden (siehe README: Voraussetzungen).")
    args.hwaccel = check_hwaccel(args.hwaccel)

    emit(phase="suche")
    files = collect_files(args.ordner, args.min_mb)
    if args.verschieben:
        tgt = os.path.abspath(os.path.expanduser(args.verschieben))
        files = [f for f in files if not f.startswith(tgt + os.sep)]
    db = open_db(args.db)
    pk = params_key(args)
    if args.stand:
        st = analysis_status(files, db, pk, args.ordner)
        emit(phase="stand", stand=st)
        print(f"{st['gesamt']} Videos: {st['analysiert']} analysiert, {st['offen']} offen, "
              f"{st['fehler']} nicht lesbar" +
              (f" ({st['andere']} davon mit anderen Einstellungen analysiert)" if st["andere"] else ""))
        for o in st["ordner"]:
            print(f"  {o['ordner']}: {o['analysiert']}/{o['gesamt']} analysiert, {o['offen']} offen")
        return
    if args.ohne_analyse:
        print("Vergleiche nur bereits analysierte Videos (vorläufiges Ergebnis).")
    else:
        analyse_all(files, db, args)
    stand = analysis_status(files, db, pk, args.ordner)
    if stand["offen"]:
        print(f"Hinweis: {stand['offen']} von {stand['gesamt']} Videos sind noch nicht analysiert – "
              "das Ergebnis ist vorläufig.")

    errs = db.execute("SELECT path, error FROM videos WHERE error IS NOT NULL").fetchall()
    errs = [e for e in errs if e[0] in set(files)]
    if errs:
        print(f"\n{len(errs)} Dateien konnten nicht analysiert werden (stehen in der Cache-DB).")

    vids = load_videos(db, files, pk)
    print(f"\nVergleiche {len(vids)} Videos …")
    pairs = find_pairs(vids, args)
    groups, parts = group_pairs(vids, pairs, args)
    print(f"{len(groups)} Dubletten-Gruppen, {len(parts)} Teil-Beziehungen.")
    write_reports(vids, groups, parts, args, stand)
    if args.verschieben:
        print()
        move_dupes(vids, groups, args)
    emit(phase="fertig", groups=len(groups), parts=len(parts))


if __name__ == "__main__":
    main()
