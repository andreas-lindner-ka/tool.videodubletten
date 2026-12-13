#!/usr/bin/env python3
"""
Video-Dubletten – Mac-Oberfläche für video_dubletten.py

Startet einen kleinen lokalen Server (nur 127.0.0.1) und öffnet die Oberfläche
als eigenes Fenster (Chrome-App-Modus) bzw. im Standardbrowser.
video_dubletten.py muss im selben Ordner liegen.

Start:  python3 video_dubletten_app.py
"""

import csv
import errno
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "video_dubletten.py")
SUPPORT = os.path.expanduser("~/Library/Application Support/Video-Dubletten")
if not sys.platform.startswith("darwin"):
    SUPPORT = os.path.expanduser("~/.video-dubletten")
os.makedirs(os.path.join(SUPPORT, "thumbs"), exist_ok=True)
SETTINGS = os.path.join(SUPPORT, "einstellungen.json")
RESULT = os.path.join(SUPPORT, "ergebnis.json")
PORTFILE = os.path.join(SUPPORT, "port.txt")
TOKEN = secrets.token_hex(16)

# ~/bin und Homebrew-Pfade ergänzen (beim Start per Doppelklick fehlen sie im PATH)
for p in (os.path.expanduser("~/bin"), "/opt/homebrew/bin", "/usr/local/bin"):
    if os.path.isdir(p) and p not in os.environ.get("PATH", ""):
        os.environ["PATH"] = p + ":" + os.environ.get("PATH", "")


# --------------------------------------------------------------------------
# Zustand
# --------------------------------------------------------------------------

def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"folders": [], "schwelle": 0.6, "schnell": False, "min_mb": 1, "last_log": None}


def save_settings(s):
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.reset()

    def reset(self):
        self.running = False
        self.phase = "bereit"
        self.done = self.total = 0
        self.bytes_done = self.bytes_total = 0
        self.found = self.cached = 0
        self.eta = None
        self.file = ""
        self.errors = []
        self.log = []
        self.message = ""
        self.started = None
        self.mode = "voll"

    def snapshot(self):
        with self.lock:
            return {k: getattr(self, k) for k in (
                "running", "phase", "done", "total", "bytes_done", "bytes_total", "found",
                "cached", "eta", "file", "message", "started", "mode")} | {
                "errors": self.errors[-50:], "error_count": len(self.errors), "log": self.log[-12:]}


JOB = Job()
LAST_PING = time.time()


def base_cmd(settings):
    cmd = [sys.executable, "-u", CLI, *settings["folders"],
           "--db", os.path.join(SUPPORT, "cache.db"),
           "--bericht", os.path.join(SUPPORT, "dubletten.html"),
           "--kein-html", "--json-fortschritt",
           "--schwelle", str(settings["schwelle"]), "--min-mb", str(settings["min_mb"])]
    if settings.get("schnell"):
        cmd.append("--schnell")
    return cmd


def run_job(settings, mode="voll"):
    """mode 'voll' = analysieren + vergleichen, 'vorlaeufig' = nur bereits Analysiertes vergleichen."""
    cmd = base_cmd(settings) + ["--ergebnis-json", RESULT + ".neu"]
    if mode == "vorlaeufig":
        cmd.append("--ohne-analyse")
    with JOB.lock:
        JOB.reset()
        JOB.running, JOB.phase, JOB.started, JOB.mode = True, "suche", time.time(), mode
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, start_new_session=True)
    except Exception as e:
        with JOB.lock:
            JOB.running, JOB.phase, JOB.message = False, "fehler", str(e)
        return
    JOB.proc = proc
    for line in proc.stdout:
        line = line.rstrip("\n")
        with JOB.lock:
            if line.startswith("@@"):
                try:
                    d = json.loads(line[2:])
                except ValueError:
                    continue
                JOB.phase = d.get("phase", JOB.phase)
                for k in ("done", "total", "bytes_done", "bytes_total", "found", "cached", "eta"):
                    if k in d:
                        setattr(JOB, k, d[k])
                if d.get("file"):
                    JOB.file = d["file"]
                if d.get("error"):
                    JOB.errors.append({"file": d.get("file"), "error": d["error"]})
                if d.get("phase") == "analyse" and "file" not in d:
                    JOB.bytes_done = JOB.bytes_total = 0
            elif line.strip():
                JOB.log.append(line)
                JOB.log = JOB.log[-200:]
    rc = proc.wait()
    with JOB.lock:
        JOB.running = False
        JOB.proc = None
        if rc == 0 and os.path.exists(RESULT + ".neu"):
            os.replace(RESULT + ".neu", RESULT)
            JOB.phase = "fertig"
        elif JOB.phase == "abgebrochen":
            JOB.message = ("Abgebrochen – bisher analysierte Videos sind gespeichert. "
                           "Beim nächsten „Dubletten suchen“ geht es dort weiter.")
        else:
            JOB.phase = "fehler"
            JOB.message = "\n".join(JOB.log[-6:]) or f"Fehlercode {rc}"
    refresh_status(settings)


# --------------------------------------------------------------------------
# Analyse-Stand (wie viele Videos sind schon analysiert?)
# --------------------------------------------------------------------------

STATUS = {"busy": False, "data": None, "error": None, "time": None}
STATUS_LOCK = threading.Lock()
STATUS_GEN = [0]


def refresh_status(settings=None):
    """Ermittelt im Hintergrund den Analyse-Stand für die aktuelle Ordnerliste."""
    settings = settings or load_settings()
    with STATUS_LOCK:
        STATUS_GEN[0] += 1
        gen = STATUS_GEN[0]
        if not settings.get("folders"):
            STATUS.update(busy=False, data=None, error=None, time=None)
            return
        STATUS["busy"] = True

    def work():
        data, err = None, None
        missing = [f for f in settings["folders"] if not os.path.exists(f)]
        if missing:
            err = "Nicht gefunden (Laufwerk angeschlossen?): " + ", ".join(missing)
        else:
            try:
                p = subprocess.run(base_cmd(settings) + ["--stand"], capture_output=True,
                                   text=True, timeout=1800)
                for line in p.stdout.splitlines():
                    if line.startswith("@@"):
                        d = json.loads(line[2:])
                        if d.get("phase") == "stand":
                            data = d["stand"]
                if data is None:
                    err = (p.stdout + p.stderr).strip().splitlines()[-1:] or ["unbekannter Fehler"]
                    err = err[0]
            except Exception as e:
                err = str(e)
        with STATUS_LOCK:
            if gen == STATUS_GEN[0]:          # nur das neueste Ergebnis zählt
                STATUS.update(busy=False, data=data, error=err, time=time.time())
    threading.Thread(target=work, daemon=True).start()


def stop_job():
    with JOB.lock:
        proc = JOB.proc
        JOB.phase = "abgebrochen"
    if proc:
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except Exception:
            proc.terminate()


# --------------------------------------------------------------------------
# Mac-Helfer
# --------------------------------------------------------------------------

def choose_folders(prompt, multiple=True):
    if sys.platform != "darwin":
        return []
    mult = " with multiple selections allowed" if multiple else ""
    script = f'''
    tell application (path to frontmost application as text)
        set fs to choose folder with prompt "{prompt}"{mult}
    end tell
    if class of fs is not list then set fs to {{fs}}
    set out to ""
    repeat with f in fs
        set out to out & POSIX path of f & linefeed
    end repeat
    return out'''
    p = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if p.returncode != 0:
        return []
    return [x.rstrip("/") or "/" for x in p.stdout.splitlines() if x.strip()]


def volumes():
    out = []
    if os.path.isdir("/Volumes"):
        for n in sorted(os.listdir("/Volumes")):
            p = os.path.join("/Volumes", n)
            if n.startswith(".") or os.path.realpath(p) == "/":
                continue  # internes Systemlaufwerk überspringen
            out.append(p)
    return out


def thumb_bytes(path, dur):
    key = hashlib.sha1(f"{path}|{os.path.getmtime(path)}".encode()).hexdigest()
    cache = os.path.join(SUPPORT, "thumbs", key + ".jpg")
    if os.path.exists(cache):
        with open(cache, "rb") as f:
            return f.read()
    t = max(0.0, (dur or 0) * 0.3)
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.1f}", "-i", path,
                        "-frames:v", "1", "-vf", "scale=240:-2", "-q:v", "5", "-f", "mjpeg", "-"],
                       capture_output=True, timeout=60)
    if p.stdout:
        with open(cache, "wb") as f:
            f.write(p.stdout)
    return p.stdout


class Mover:
    """Verschieben im Hintergrund – mit Fortschritt, Prüfung und Bericht."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancel = False
        self.running = False
        self.done = self.total = 0
        self.bytes_done = self.bytes_total = 0
        self.file = ""
        self.target = self.log = None
        self.moved, self.failed = [], []
        self.started = self.finished = None
        self.cancelled = False

    def snapshot(self):
        with self.lock:
            return {"running": self.running, "done": self.done, "total": self.total,
                    "bytes_done": self.bytes_done, "bytes_total": self.bytes_total,
                    "file": self.file, "target": self.target, "log": self.log,
                    "moved_count": len(self.moved), "failed": self.failed[-500:],
                    "failed_count": len(self.failed), "started": self.started,
                    "finished": self.finished, "cancelled": self.cancelled}


MOVER = Mover()


def explain_error(e, src=None, target=None):
    """Technische Fehlermeldung in verständliches Deutsch übersetzen."""
    no = getattr(e, "errno", None)
    if no == errno.EROFS:
        return ("Laufwerk ist schreibgeschützt – oft ist eine externe Platte NTFS-formatiert, "
                "und macOS kann NTFS nur lesen, nicht verändern.")
    if no in (errno.EACCES, errno.EPERM):
        return ("Keine Berechtigung. Datei/Ordner ist schreibgeschützt, oder macOS erlaubt der App den "
                "Zugriff nicht (Systemeinstellungen → Datenschutz & Sicherheit → Dateien und Ordner bzw. "
                "Festplattenvollzugriff).")
    if no == errno.ENOSPC:
        return "Kein Platz mehr auf dem Ziellaufwerk."
    if no == errno.ENOENT:
        return "Datei nicht gefunden – Laufwerk nicht angeschlossen oder Datei schon verschoben/gelöscht?"
    if no == errno.ENAMETOOLONG:
        return "Dateiname oder Pfad zu lang für das Ziellaufwerk."
    if no == errno.EINVAL:
        return "Ungültiger Dateiname für das Ziellaufwerk (z. B. Sonderzeichen auf FAT/exFAT)."
    return f"{type(e).__name__}: {e}"


def _same_device(a, b):
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def move_worker(items, target):
    M = MOVER
    try:
        os.makedirs(target, exist_ok=True)
    except Exception as e:
        with M.lock:
            M.failed = [{"path": "", "error": "Zielordner kann nicht angelegt werden: " + explain_error(e)}]
            M.running, M.finished = False, time.time()
        return
    log_path = os.path.join(target, "verschoben.csv")
    with M.lock:
        M.log = log_path
    s = load_settings()
    s["last_log"] = log_path
    logs = [l for l in s.get("move_logs", []) if l != log_path] + [log_path]
    s["move_logs"] = logs[-50:]
    save_settings(s)

    new = not os.path.exists(log_path)
    try:
        log = open(log_path, "a", newline="", encoding="utf-8")
    except Exception as e:
        with M.lock:
            M.failed = [{"path": "", "error": "Protokoll im Zielordner nicht schreibbar: " + explain_error(e)}]
            M.running, M.finished = False, time.time()
        return
    w = csv.writer(log, delimiter=";")
    if new:
        w.writerow(["alt", "neu", "behalten_in_gruppe"])

    def fail(src, msg, size=0):
        with M.lock:
            M.failed.append({"path": src, "error": msg})
            M.done += 1
            M.bytes_done += size

    for it in items:
        if M.cancel:
            break
        src = it["path"]
        with M.lock:
            M.file = src
        if not os.path.exists(src):
            fail(src, explain_error(OSError(errno.ENOENT, "")))
            continue
        size = os.path.getsize(src)
        gdir = os.path.join(target, f"Gruppe_{int(it['group']):04d}")
        try:
            os.makedirs(gdir, exist_ok=True)
        except Exception as e:
            fail(src, "Zielordner nicht anlegbar: " + explain_error(e), size)
            continue
        cross = not _same_device(src, gdir)
        if cross:
            try:
                if shutil.disk_usage(gdir).free < size + 50 * 2**20:
                    fail(src, "Kein Platz mehr auf dem Ziellaufwerk.", size)
                    continue
            except OSError:
                pass
        stem, ext = os.path.splitext(os.path.basename(src))
        dst, n = os.path.join(gdir, stem + ext), 1
        while os.path.exists(dst):
            dst = os.path.join(gdir, f"{stem}_{n}{ext}")
            n += 1
        try:
            shutil.move(src, dst)
        except Exception as e:
            # halb kopierte Datei am Ziel aufräumen, Original ist noch da
            if cross and os.path.exists(src) and os.path.exists(dst):
                try:
                    os.remove(dst)
                except OSError:
                    pass
            msg = explain_error(e)
            if os.path.exists(dst) and os.path.exists(src):
                msg += " (Kopie liegt im Ziel, Original konnte nicht gelöscht werden)"
            fail(src, msg, size)
            continue
        # Prüfen, ob es wirklich geklappt hat
        if not os.path.exists(dst) or os.path.getsize(dst) != size:
            fail(src, "Prüfung fehlgeschlagen: Datei im Ziel fehlt oder hat falsche Größe.", size)
            continue
        w.writerow([src, dst, it.get("keep", "")])
        log.flush()
        with M.lock:
            M.moved.append({"path": src, "new": dst})
            M.done += 1
            M.bytes_done += size
        if os.path.exists(src):
            fail_note = "Kopie liegt im Ziel, aber das Original existiert noch."
            with M.lock:
                M.failed.append({"path": src, "error": fail_note})
    log.close()
    with M.lock:
        M.running = False
        M.cancelled = M.cancel
        M.file = ""
        M.finished = time.time()
    # Bericht dauerhaft merken (übersteht Neustart der App)
    s = load_settings()
    snap = MOVER.snapshot()
    s["last_move"] = {k: snap[k] for k in ("target", "log", "moved_count", "failed", "failed_count",
                                           "done", "total", "finished", "cancelled", "started")}
    save_settings(s)


def start_move(items, target):
    M = MOVER
    with M.lock:
        if M.running:
            return False
        M.__init__()
        M.running = True
        M.total = len(items)
        M.bytes_total = sum(os.path.getsize(i["path"]) for i in items if os.path.exists(i["path"]))
        M.target = target
        M.started = time.time()
    threading.Thread(target=move_worker, args=(items, target), daemon=True).start()
    return True


def moved_map():
    """alt -> neu aus allen bekannten Verschiebe-Protokollen."""
    s = load_settings()
    out = {}
    for lp in s.get("move_logs", []) + ([s["last_log"]] if s.get("last_log") else []):
        try:
            with open(lp, encoding="utf-8") as f:
                for row in list(csv.reader(f, delimiter=";"))[1:]:
                    if len(row) >= 2:
                        out[row[0]] = row[1]
        except OSError:
            pass
    return out


def undo_moves(log_path):
    with open(log_path, encoding="utf-8") as f:
        rows = list(csv.reader(f, delimiter=";"))[1:]
    back, failed = 0, []
    for old, new, *_ in reversed(rows):
        if os.path.exists(new) and not os.path.exists(old):
            try:
                os.makedirs(os.path.dirname(old), exist_ok=True)
                shutil.move(new, old)
                back += 1
            except Exception as e:
                failed.append({"path": old, "error": explain_error(e)})
        elif not os.path.exists(new) and not os.path.exists(old):
            failed.append({"path": old, "error": "Weder am alten noch am neuen Ort zu finden."})
    if not failed:
        os.rename(log_path, log_path + f".rueckgaengig_{int(time.time())}")
    return back, failed


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if "json" in ctype or "html" in ctype else "max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self, qs=None):
        tok = self.headers.get("X-Token") or (qs or {}).get("t", [None])[0]
        return tok == TOKEN

    def do_GET(self):
        global LAST_PING
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            return self.send(200, PAGE.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        if u.path == "/ping":
            return self.send(200, {"app": "video-dubletten"})
        if not self.authorized(qs):
            return self.send(403, {"error": "forbidden"})
        if u.path == "/api/state":
            LAST_PING = time.time()
            with STATUS_LOCK:
                stand = dict(STATUS)
            return self.send(200, {"job": JOB.snapshot(), "settings": load_settings(),
                                   "has_result": os.path.exists(RESULT),
                                   "result_mtime": os.path.getmtime(RESULT) if os.path.exists(RESULT) else None,
                                   "stand": stand, "move": MOVER.snapshot(),
                                   "last_move": load_settings().get("last_move")})
        if u.path == "/api/result":
            if not os.path.exists(RESULT):
                return self.send(200, {})
            with open(RESULT, encoding="utf-8") as f:
                res = json.load(f)
            res["mtime"] = os.path.getmtime(RESULT)
            mm = moved_map()
            for g in res.get("groups", []):
                for fl in g["files"]:
                    fl["exists"] = os.path.exists(fl["path"])
                    if not fl["exists"]:
                        nw = mm.get(fl["path"])
                        if nw and os.path.exists(nw):
                            fl["status"], fl["new"] = "verschoben", nw
                        else:
                            fl["status"] = "fehlt"
            return self.send(200, res)
        if u.path == "/api/thumb":
            path = qs.get("p", [""])[0]
            try:
                data = thumb_bytes(path, float(qs.get("d", ["0"])[0]))
            except Exception:
                data = b""
            return self.send(200 if data else 404, data or b"", "image/jpeg")
        return self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.authorized():
            return self.send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(n) or b"{}")
        path = urllib.parse.urlparse(self.path).path
        s = load_settings()

        if path == "/api/choose":
            new = choose_folders("Ordner mit Videos auswählen")
            for f in new:
                if f not in s["folders"]:
                    s["folders"].append(f)
            save_settings(s)
            refresh_status(s)
            return self.send(200, s)
        if path == "/api/volumes":
            return self.send(200, {"volumes": volumes()})
        if path == "/api/settings":
            changed = any(k in data and data[k] != s.get(k) for k in ("folders", "schnell", "min_mb"))
            for k in ("folders", "schwelle", "schnell", "min_mb"):
                if k in data:
                    s[k] = data[k]
            save_settings(s)
            if changed and not JOB.running:
                refresh_status(s)
            return self.send(200, s)
        if path == "/api/start":
            if JOB.running:
                return self.send(409, {"error": "läuft bereits"})
            if not s["folders"]:
                return self.send(400, {"error": "Bitte zuerst Ordner hinzufügen."})
            missing = [f for f in s["folders"] if not os.path.exists(f)]
            if missing:
                return self.send(400, {"error": "Nicht gefunden (Laufwerk angeschlossen?):\n" + "\n".join(missing)})
            for tool in ("ffmpeg", "ffprobe"):
                if not shutil.which(tool):
                    return self.send(400, {"error": f"{tool} fehlt. Bitte nach ~/bin kopieren (siehe README)."})
            mode = "vorlaeufig" if data.get("vorlaeufig") else "voll"
            threading.Thread(target=run_job, args=(s, mode), daemon=True).start()
            return self.send(200, {"ok": True})
        if path == "/api/status":
            if not JOB.running:
                refresh_status(s)
            return self.send(200, {"ok": True})
        if path == "/api/stop":
            stop_job()
            return self.send(200, {"ok": True})
        if path == "/api/reveal":
            subprocess.run(["open", "-R", data["path"]])
            return self.send(200, {"ok": True})
        if path == "/api/open":
            subprocess.run(["open", data["path"]])
            return self.send(200, {"ok": True})
        if path == "/api/move":
            target = data.get("target") or (choose_folders(
                "Zielordner für die Dubletten wählen", multiple=False) or [None])[0]
            if not target:
                return self.send(200, {"cancelled": True})
            for it in data["items"]:
                if it["path"].startswith(target.rstrip("/") + "/"):
                    return self.send(400, {"error": "Mindestens eine Datei liegt bereits im Zielordner."})
            if JOB.running:
                return self.send(409, {"error": "Bitte warten, bis die Suche fertig ist."})
            if not start_move(data["items"], target):
                return self.send(409, {"error": "Es wird bereits verschoben."})
            return self.send(200, {"started": True, "target": target})
        if path == "/api/move_stop":
            MOVER.cancel = True
            return self.send(200, {"ok": True})
        if path == "/api/move_dismiss":
            s.pop("last_move", None)
            save_settings(s)
            return self.send(200, {"ok": True})
        if path == "/api/reset":
            if JOB.running:
                return self.send(409, {"error": "Bitte zuerst die laufende Suche abbrechen."})
            level = data.get("level", "ergebnis")
            for f in (RESULT, RESULT + ".neu"):
                if os.path.exists(f):
                    os.remove(f)
            if level in ("alles", "cache"):
                old = load_settings()   # "Rückgängig" und Verschiebe-Status sollen erhalten bleiben
                if os.path.exists(SETTINGS):
                    os.remove(SETTINGS)
                s2 = load_settings()
                for k in ("last_log", "move_logs", "last_move"):
                    if old.get(k):
                        s2[k] = old[k]
                save_settings(s2)
                shutil.rmtree(os.path.join(SUPPORT, "thumbs"), ignore_errors=True)
                os.makedirs(os.path.join(SUPPORT, "thumbs"), exist_ok=True)
            if level == "cache":
                for f in ("cache.db", "dubletten.csv", "dubletten.html"):
                    fp = os.path.join(SUPPORT, f)
                    if os.path.exists(fp):
                        os.remove(fp)
            with JOB.lock:
                JOB.reset()
            refresh_status()
            return self.send(200, {"ok": True, "settings": load_settings()})
        if path == "/api/undo":
            log = s.get("last_log")
            if not log or not os.path.exists(log):
                return self.send(400, {"error": "Nichts zum Rückgängigmachen."})
            if MOVER.running:
                return self.send(409, {"error": "Bitte warten, bis das Verschieben fertig ist."})
            back, failed = undo_moves(log)
            if not failed:
                s["last_log"] = None
                s["move_logs"] = [l for l in s.get("move_logs", []) if l != log]
                s.pop("last_move", None)
            save_settings(s)
            return self.send(200, {"back": back, "failed": failed})
        return self.send(404, {"error": "not found"})


# --------------------------------------------------------------------------
# Oberfläche
# --------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Video-Dubletten</title>
<link rel="icon" href="data:image/png;base64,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">
<style>
:root{--bg:#f5f5f7;--card:#fff;--fg:#1d1d1f;--mut:#86868b;--line:#e5e5ea;--acc:#0a84ff;
--ok:#28a745;--okbg:#eaf7ee;--warn:#d98a00;--red:#d70015;--bar:#e8e8ed}
@media (prefers-color-scheme:dark){:root{--bg:#1c1c1e;--card:#2c2c2e;--fg:#f5f5f7;--mut:#98989d;
--line:#3a3a3c;--okbg:#1f3326;--bar:#3a3a3c;--red:#ff6961}}
*{box-sizing:border-box}
body{margin:0;font:13px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif;
background:var(--bg);color:var(--fg);-webkit-font-smoothing:antialiased}
header{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 85%,transparent);
backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-bottom:1px solid var(--line);
padding:14px 24px;display:flex;align-items:center;gap:12px}
header h1{font-size:17px;margin:0;font-weight:600;flex:1}
main{max-width:1100px;margin:0 auto;padding:20px 24px 60px}
.card{background:var(--card);border-radius:12px;padding:16px 18px;margin-bottom:16px;
box-shadow:0 1px 2px rgba(0,0,0,.06)}
.card h2{font-size:13px;font-weight:600;margin:0 0 10px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--fg);
padding:5px 12px;border-radius:7px;cursor:pointer}
button:hover{filter:brightness(.96)} button:disabled{opacity:.45;cursor:default}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600;padding:7px 18px}
button.danger{color:var(--red)}
.folders{list-style:none;margin:0 0 10px;padding:0}
.folders li{display:flex;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--line)}
.folders li span{flex:1;word-break:break-all} .folders li.missing span{color:var(--red)}
.x{border:none;background:none;color:var(--mut);font-size:16px;padding:0 6px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.settings{display:flex;gap:28px;flex-wrap:wrap;align-items:center;margin-top:4px}
.settings label{display:flex;align-items:center;gap:8px}
input[type=range]{width:160px}
input[type=number]{font:inherit;background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:3px 6px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.chip{border-radius:20px;padding:3px 12px;font-size:12px}
.bar{height:8px;background:var(--bar);border-radius:5px;overflow:hidden;margin:10px 0 8px}
.bar>div{height:100%;background:var(--acc);border-radius:5px;transition:width .4s}
.bar.indet>div{width:30%!important;animation:ind 1.2s infinite ease-in-out}
@keyframes ind{0%{margin-left:-30%}100%{margin-left:100%}}
.pinfo{display:flex;justify-content:space-between;gap:12px;color:var(--mut);font-size:12px}
.cur{color:var(--mut);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.phase{font-size:15px;font-weight:600}
.summary{display:flex;gap:28px;flex-wrap:wrap;margin-bottom:12px}
.summary b{font-size:22px;display:block;font-weight:600}
.summary div{color:var(--mut)}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;position:sticky;top:57px;z-index:4;
background:var(--bg);padding:8px 0}
.toolbar .sel{color:var(--mut);margin-left:auto}
.group{background:var(--card);border-radius:12px;margin-bottom:12px;overflow:hidden;
box-shadow:0 1px 2px rgba(0,0,0,.06)}
.ghead{padding:9px 14px;font-weight:600;border-bottom:1px solid var(--line);display:flex;gap:10px}
.ghead span{color:var(--mut);font-weight:400}
.file{display:grid;grid-template-columns:28px 136px 1fr auto;gap:12px;align-items:center;
padding:8px 14px;border-bottom:1px solid var(--line)}
.file:last-child{border-bottom:none}
.file.keep{background:var(--okbg)} .file.gone{opacity:.4}
.file.gone .name{text-decoration:line-through}
.file img{width:136px;height:76px;object-fit:cover;border-radius:6px;background:var(--bar);display:block}
.name{font-weight:600;word-break:break-all}
.dir{color:var(--mut);font-size:11.5px;word-break:break-all}
.meta{display:flex;gap:6px;flex-wrap:wrap;margin-top:4px}
.tag{font-size:11px;padding:1px 7px;border-radius:5px;background:var(--bar);color:var(--fg)}
.tag.best{background:var(--ok);color:#fff}
.tag.dup{background:var(--warn);color:#fff}
.acts{display:flex;flex-direction:column;gap:5px;align-items:stretch}
.acts button{font-size:12px;padding:3px 10px}
.keepbtn{font-size:11.5px;color:var(--acc);border:none;background:none;padding:0;cursor:pointer;text-align:left}
input[type=checkbox]{width:16px;height:16px}
.empty{color:var(--mut);text-align:center;padding:30px}
.msg{white-space:pre-wrap;color:var(--red);margin-top:8px}
details summary{cursor:pointer;color:var(--mut);margin:16px 0 8px}
.resetbox{margin-top:12px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--bg)}
.ropt{display:grid;grid-template-columns:250px 1fr;gap:14px;align-items:start;padding:10px 0;border-bottom:1px solid var(--line);font-size:12.5px}
.ropt button{width:100%}
.ropt.warn{background:color-mix(in srgb,var(--red) 7%,transparent);margin:0 -14px;padding:10px 14px;border-bottom:none}
@media (max-width:700px){.ropt{grid-template-columns:1fr}}
.stand .big{font-size:15px} .stand .big b{font-size:20px}
.stand .bar>div{background:var(--ok)}
.sfold{list-style:none;margin:8px 0 0;padding:0;font-size:12px}
.sfold li{display:grid;grid-template-columns:minmax(160px,max-content) minmax(120px,320px) 44px;gap:10px;align-items:center;padding:3px 0}
.sfold .bar{margin:0;height:6px}
.hint{margin-top:10px;padding:8px 12px;border-radius:8px;font-size:12.5px;
background:color-mix(in srgb,var(--warn) 12%,transparent)}
.prelim{border-left:4px solid var(--warn)}
.file.missing{opacity:.55}
.tag.err{background:var(--red);color:#fff}
.tag.okm{background:var(--ok);color:#fff}
.ferr{color:var(--red);font-size:12px;margin-top:3px}
.mvok{border-left:4px solid var(--ok)} .mvbad{border-left:4px solid var(--red)}
.flist{max-height:260px;overflow:auto;margin:8px 0 0;padding:0;list-style:none;font-size:12px}
.flist li{padding:5px 0;border-bottom:1px solid var(--line)}
.flist li b{word-break:break-all}
.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#1d1d1f;color:#fff;
padding:10px 18px;border-radius:10px;opacity:0;transition:opacity .3s;pointer-events:none;z-index:9;max-width:80%}
.toast.on{opacity:.95}
</style></head><body>
<header><h1><img src="data:image/png;base64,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" style="width:26px;height:26px;vertical-align:-6px;margin-right:6px">Video-Dubletten</h1><span id="hdr" class="cur"></span></header>
<main>
<section class="card" id="setup">
  <h2>Ordner &amp; Laufwerke</h2>
  <ul class="folders" id="folders"></ul>
  <div class="row">
    <button onclick="addFolders()">＋ Ordner hinzufügen…</button>
    <button onclick="showVolumes()">Externe Laufwerke…</button>
    <button onclick="toggleReset()" style="margin-left:auto">↺ Zurücksetzen…</button>
  </div>
  <div class="chips" id="vols"></div>
  <div class="resetbox" id="resetbox" hidden>
    <b>Was soll zurückgesetzt werden?</b>
    <div class="ropt">
      <button onclick="doReset('ergebnis')">Nur Ergebnis verwerfen</button>
      <div><b>Leert die Ergebnisliste.</b> Ordnerliste und Einstellungen bleiben, ebenso alle bereits analysierten Videos.
        Ein neuer Klick auf „Dubletten suchen“ ist danach in wenigen Sekunden fertig.</div>
    </div>
    <div class="ropt">
      <button onclick="doReset('alles')">Alles zurücksetzen</button>
      <div><b>Startet die Oberfläche wie neu:</b> Ordnerliste, Einstellungen, Ergebnis und Vorschaubilder werden gelöscht.
        Bereits analysierte Videos bleiben gespeichert und müssen nicht neu eingelesen werden.</div>
    </div>
    <div class="ropt warn">
      <button class="danger" onclick="doReset('cache')">Alles inkl. Analyse-Zwischenspeicher</button>
      <div><b>⚠️ Kompletter Neustart.</b> Wie „Alles zurücksetzen“, zusätzlich wird die gespeicherte Analyse aller Videos gelöscht.
        Beim nächsten Suchen wird <b>jedes Video neu eingelesen</b> – bei großen Sammlungen dauert das viele Stunden.
        Nur nötig, wenn Ergebnisse offensichtlich falsch sind oder viel Speicherplatz frei werden soll.</div>
    </div>
    <div class="row" style="margin-top:10px;align-items:center">
      <button onclick="toggleReset()">Abbrechen</button>
      <span class="dir">In allen Fällen gilt: Deine Videos werden nicht angefasst, und „Rückgängig“ für bereits verschobene Dateien funktioniert weiterhin.</span>
    </div>
  </div>
  <h2 style="margin-top:18px">Einstellungen</h2>
  <div class="settings">
    <label title="Wie viel Bildinhalt übereinstimmen muss">Strenge
      <input type="range" id="schwelle" min="0.4" max="0.9" step="0.05" oninput="setS()">
      <span id="schwelleV"></span></label>
    <label><input type="checkbox" id="schnell" onchange="setS()"> Schnellmodus (ungenauer)</label>
    <label>Min. Dateigröße <input type="number" id="minmb" min="0" style="width:60px" onchange="setS()"> MB</label>
  </div>
  <div class="row" style="margin-top:16px">
    <button class="primary" id="startBtn" onclick="start()">Dubletten suchen</button>
  </div>
</section>

<section class="card" id="progress" hidden>
  <div class="row"><div class="phase" id="phase" style="flex:1"></div>
    <button class="danger" id="stopBtn" onclick="stop()">Abbrechen</button></div>
  <div class="bar" id="bar"><div id="barfill" style="width:0"></div></div>
  <div class="pinfo"><span id="pleft"></span><span id="pright"></span></div>
  <div class="cur" id="pfile"></div>
  <div class="msg" id="pmsg"></div>
</section>

<section class="card stand" id="stand" hidden>
  <div class="row"><h2 style="flex:1;margin:0">Analyse-Stand</h2>
    <button id="standRefresh" onclick="refreshStand()" title="Neu zählen">↻ Aktualisieren</button></div>
  <div id="standBody" style="margin-top:8px"></div>
</section>

<section class="card" id="moveCard" hidden></section>

<section id="results"></section>
</main>
<div class="toast" id="toast"></div>

<script>
const T = "__TOKEN__";
let S = {}, R = null, shown = 50, gone = new Set(), lastPhase = null;
let unsel = new Set(), MV = null, LM = null, wasMoving = false, failMap = new Map();
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path, body) {
  const r = await fetch(path, body === undefined ? {headers:{'X-Token':T}} :
    {method:'POST', headers:{'X-Token':T,'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
function toast(t, ms=3500){const e=$('toast');e.textContent=t;e.classList.add('on');
  clearTimeout(e._t);e._t=setTimeout(()=>e.classList.remove('on'),ms)}
const size = b => { const u=['B','KB','MB','GB','TB']; let i=0; while(b>=1024&&i<4){b/=1024;i++} return (i?b.toFixed(1):b)+' '+u[i] };
const dur = s => { s=Math.round(s||0); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
  return h ? `${h}:${String(m).padStart(2,'0')}:${String(x).padStart(2,'0')}` : `${m}:${String(x).padStart(2,'0')}` };
const base = p => p.split('/').pop(), dirn = p => p.slice(0, p.lastIndexOf('/'));

function renderSettings() {
  $('folders').innerHTML = S.folders.length ? S.folders.map((f,i) =>
    `<li><span>📁 ${esc(f)}</span><button class="x" title="Entfernen" onclick="rmFolder(${i})">✕</button></li>`).join('')
    : '<li><span style="color:var(--mut)">Noch keine Ordner gewählt.</span></li>';
  $('schwelle').value = S.schwelle; $('schwelleV').textContent = Math.round(S.schwelle*100)+' %';
  $('schnell').checked = !!S.schnell; $('minmb').value = S.min_mb;
}
async function addFolders(){ S = await api('/api/choose', {}); renderSettings() }
async function rmFolder(i){ S.folders.splice(i,1); S = await api('/api/settings', {folders:S.folders}); renderSettings() }
async function showVolumes(){
  const v = (await api('/api/volumes', {})).volumes;
  $('vols').innerHTML = v.length ? v.map(p => `<button class="chip" onclick="addPath('${esc(p).replace(/'/g,"\\'")}')">＋ ${esc(base(p))}</button>`).join('')
    : '<span style="color:var(--mut)">Keine externen Laufwerke angeschlossen.</span>';
}
async function addPath(p){ if(!S.folders.includes(p)) S.folders.push(p); S = await api('/api/settings',{folders:S.folders}); renderSettings() }
async function setS(){
  $('schwelleV').textContent = Math.round($('schwelle').value*100)+' %';
  S = await api('/api/settings', {schwelle:+$('schwelle').value, schnell:$('schnell').checked, min_mb:+$('minmb').value});
}
async function start(vorlaeufig){
  try { await api('/api/start', {vorlaeufig: !!vorlaeufig}); gone.clear(); poll(true) } catch(e){ alert(e.message) } }
async function refreshStand(){ try { await api('/api/status', {}); poll() } catch(e){ alert(e.message) } }
const num = n => Number(n||0).toLocaleString('de-DE');
function renderStand(st, job){
  const el = $('stand');
  if (job.running || (!st.data && !st.busy && !st.error)) { el.hidden = true; setStartLabel(null); return }
  el.hidden = false;
  $('standRefresh').disabled = st.busy;
  const d = st.data;
  let h = '';
  if (st.busy) h += '<div class="dir">Zähle analysierte Videos …</div>';
  if (st.error && !st.busy) h += `<div class="msg">${esc(st.error)}</div>`;
  if (d && !st.busy) {
    const pct = d.gesamt ? d.analysiert / d.gesamt * 100 : 0;
    h += `<div class="big"><b>${num(d.analysiert)}</b> von ${num(d.gesamt)} Videos analysiert`
       + (d.offen ? ` · <b>${num(d.offen)}</b> noch offen` : '')
       + (d.fehler ? ` · ${num(d.fehler)} nicht lesbar` : '') + `</div>
       <div class="bar"><div style="width:${pct.toFixed(1)}%"></div></div>`;
    if (d.ordner && d.ordner.length > 1)
      h += '<ul class="sfold">' + d.ordner.map(o => {
        const q = o.gesamt ? o.analysiert / o.gesamt * 100 : 0;
        return `<li><span class="dir" title="${esc(o.ordner)}">📁 ${esc(base(o.ordner) || o.ordner)} · ${num(o.analysiert)} / ${num(o.gesamt)}</span>
          <div class="bar"><div style="width:${q.toFixed(1)}%"></div></div><span class="dir">${Math.round(q)} %</span></li>`
      }).join('') + '</ul>';
    if (d.andere)
      h += `<div class="hint">⚠️ <b>${num(d.andere)} Videos</b> wurden schon einmal mit einer anderen Einstellung
        (Schnellmodus an/aus) analysiert und zählen deshalb als offen. Stellst du die frühere Einstellung wieder ein,
        sind sie sofort wieder verfügbar – sonst werden sie neu eingelesen.</div>`;
    if (d.offen && d.analysiert >= 2)
      h += `<div class="row" style="margin-top:12px"><button onclick="start(true)">Bisherige Dubletten anzeigen</button>
        <span class="dir" style="flex:1;word-break:normal">Vergleicht nur die ${num(d.analysiert)} schon analysierten Videos, ohne weiter einzulesen –
        dauert meist nur Sekunden bis wenige Minuten. Das Ergebnis ist <b>vorläufig</b>: Dubletten, deren Gegenstück noch
        nicht analysiert ist, fehlen noch. Verschieben ist trotzdem sicher.</span></div>`;
    else if (!d.offen && d.gesamt)
      h += '<div class="dir" style="margin-top:6px">✓ Alle Videos sind analysiert – „Dubletten suchen“ ist in kurzer Zeit fertig.</div>';
  }
  $('standBody').innerHTML = h;
  setStartLabel(d && !st.busy ? d : null);
}
function setStartLabel(d){
  $('startBtn').textContent = d && d.offen && d.analysiert ? `Weiter analysieren & Dubletten suchen (${num(d.offen)} offen)` : 'Dubletten suchen';
}
async function stop(){ await api('/api/stop', {}) }
function toggleReset(){ $('resetbox').hidden = !$('resetbox').hidden }
async function doReset(level){
  const msg = {ergebnis:'Das angezeigte Ergebnis verwerfen?',
               alles:'Ordnerliste, Einstellungen, Ergebnis und Vorschaubilder zurücksetzen?',
               cache:'Wirklich ALLES inkl. Analyse-Zwischenspeicher löschen?\n\nBeim nächsten Suchen wird jedes Video neu eingelesen – bei großen Sammlungen dauert das viele Stunden.'}[level];
  if (!confirm(msg)) return;
  try {
    const r = await api('/api/reset', {level});
    R = null; gone.clear(); lastPhase = null; shown = 50;
    $('results').innerHTML = ''; $('vols').innerHTML = ''; $('resetbox').hidden = true;
    S = r.settings; renderSettings(); poll(true);
    toast(level === 'ergebnis' ? 'Ergebnis verworfen' : 'Zurückgesetzt');
  } catch(e){ alert(e.message) }
}

const PH = {suche:'Suche Videodateien …', analyse:'Analysiere Videos …', vergleich:'Vergleiche Videos …',
  fertig:'Fertig', abgebrochen:'Abgebrochen', fehler:'Fehler', bereit:'Bereit'};
function renderJob(j){
  const p = $('progress');
  if (j.phase === 'bereit' && !j.running) { p.hidden = true; return }
  p.hidden = false;
  const pre = j.mode === 'vorlaeufig';
  $('phase').textContent = pre && j.phase === 'vergleich' ? 'Vergleiche bisher analysierte Videos …'
    : pre && j.phase === 'fertig' ? 'Fertig – vorläufiges Ergebnis' : (PH[j.phase] || j.phase);
  $('stopBtn').hidden = !j.running;
  $('startBtn').disabled = j.running;
  let pct = 0, indet = false, left = '', right = '';
  if (j.phase === 'suche') indet = true;
  else if (j.phase === 'analyse') {
    const frac = j.bytes_total ? j.bytes_done / j.bytes_total : (j.total ? j.done / j.total : 1);
    pct = 2 + frac * 88;
    left = `${j.done} von ${j.total} Videos analysiert` + (j.cached ? ` · ${j.cached} aus Zwischenspeicher` : '');
    if (j.eta != null && j.done && j.done < j.total) right = `Restzeit ca. ${dur(j.eta)}`;
  } else if (j.phase === 'vergleich') {
    pct = 90 + (j.total ? j.done / j.total : 1) * 10;
    left = `${j.done} von ${j.total} Kandidatenpaaren geprüft`;
  } else if (j.phase === 'fertig') { pct = 100; left = pre ? 'Vergleich der bisher analysierten Videos abgeschlossen' : 'Analyse abgeschlossen' }
  else { pct = 0 }
  $('bar').classList.toggle('indet', indet);
  $('barfill').style.width = pct + '%';
  if (j.running && j.started) right = (right ? right + ' · ' : '') + `läuft seit ${dur(Date.now()/1000 - j.started)}`;
  $('pleft').textContent = left; $('pright').textContent = right;
  $('pfile').textContent = j.running && j.file ? '▸ ' + j.file : '';
  $('pmsg').textContent = ((j.message || '') + (j.error_count ? `\n${j.error_count} Datei(en) nicht lesbar, z. B. ${base(j.errors[0].file||'')}: ${j.errors[0].error}` : '')).trim();
  $('hdr').textContent = j.running ? `${Math.round(pct)} %` : '';
  document.title = j.running ? `${Math.round(pct)} % – Video-Dubletten` : 'Video-Dubletten';
}

let timer;
async function poll(force){
  clearTimeout(timer);
  try {
    const st = await api('/api/state');
    if (!S.folders || force) { S = st.settings; renderSettings() }
    renderJob(st.job);
    renderStand(st.stand || {}, st.job);
    if (!st.job.running && st.result_mtime && (!R || R.mtime !== st.result_mtime)) loadResult();
    lastPhase = st.job.phase;
    MV = st.move; LM = st.last_move;
    failMap = new Map((LM?.failed || []).map(f => [f.path, f.error]));
    renderMove();
    if (wasMoving && !MV.running) { loadResult(true); const l = LM || {};
      toast(l.failed_count ? `Verschieben fertig – ${l.failed_count} Problem(e), siehe Bericht` : `Verschieben fertig – ${l.moved_count||0} Dateien`, 6000) }
    wasMoving = MV.running;
    timer = setTimeout(poll, st.job.running || st.stand?.busy || MV.running ? 700 : 4000);
  } catch(e) { timer = setTimeout(poll, 3000) }
}

async function loadResult(keep){ R = await api('/api/result'); gone.clear();
  if (!keep) { shown = 50; unsel.clear() } renderResult(keep) }

const movable = f => !f.keep && f.exists !== false && !gone.has(f.path);
function selItems(){
  const out = [];
  (R?.groups || []).forEach((g, gi) => g.files.forEach(f => {
    if (movable(f) && !unsel.has(f.path)) out.push({path:f.path, group:gi+1, keep:g.keep, size:f.size, gi}) }));
  return out;
}
function selected(){ return selItems().map(i => i.path) }
function toggleSel(cb){ cb.checked ? unsel.delete(cb.dataset.path) : unsel.add(cb.dataset.path); updSel() }
function updSel(){
  const it = selItems();
  const bytes = it.reduce((a, i) => a + i.size, 0);
  const hidden = it.filter(i => i.gi >= shown).length;
  $('selInfo').textContent = it.length ? `${num(it.length)} ausgewählt · ${size(bytes)}`
    + (hidden ? ` (davon ${num(hidden)} in noch nicht angezeigten Gruppen)` : '') : 'nichts ausgewählt';
  $('moveBtn').disabled = !it.length || (MV && MV.running);
}
function setKeep(gi, path){
  const g = R.groups[gi], nk = g.files.find(f => f.path === path), ok = g.files.find(f => f.keep);
  if (ok && nk) { ok.sim = nk.sim; nk.sim = 1 }
  g.keep = path; g.files.forEach(f => f.keep = f.path === path);
  renderResult(true);
}
function fileRow(f, gi){
  const isGone = gone.has(f.path) || f.status === 'verschoben';
  const isMissing = !isGone && f.exists === false;
  const ferr = failMap.get(f.path);
  const J = x => JSON.stringify(x).replace(/'/g,"&#39;");
  const tags = [
    f.keep ? '<span class="tag best">behalten</span>' : `<span class="tag dup">Dublette · ${Math.round(f.sim*100)} %</span>`,
    `<span class="tag">${f.width}×${f.height}</span>`, `<span class="tag">${dur(f.duration)}</span>`,
    `<span class="tag">${size(f.size)}</span>`, `<span class="tag">${esc(f.codec)}</span>`,
    f.bitrate ? `<span class="tag">${Math.round(f.bitrate/1000)} kb/s</span>` : '',
    f.area && f.area < 0.92 ? '<span class="tag">schwarze Balken</span>' : '',
    isGone ? '<span class="tag okm">✓ verschoben</span>' : '',
    isMissing ? '<span class="tag err">nicht gefunden</span>' : '',
    ferr && !isGone ? '<span class="tag err">✗ nicht verschoben</span>' : ''].join('');
  const q = `/api/thumb?t=${T}&p=${encodeURIComponent(f.path)}&d=${f.duration}`;
  return `<div class="file ${f.keep?'keep':''} ${isGone?'gone':''} ${isMissing?'missing':''}">
    <div>${f.keep||isGone||isMissing||gi<0 ? '' : `<input type="checkbox" class="mv" data-path="${esc(f.path)}" data-g="${gi}" ${unsel.has(f.path)?'':'checked'} onchange="toggleSel(this)">`}</div>
    <img loading="lazy" src="${q}" onerror="this.style.visibility='hidden'">
    <div><div class="name">${esc(base(f.path))}</div><div class="dir">${esc(dirn(f.path))}</div>
      <div class="meta">${tags}</div>
      ${isGone && f.new ? `<div class="dir">→ ${esc(f.new)}</div>` : ''}
      ${isMissing ? '<div class="ferr">Datei ist am alten Ort nicht vorhanden – Laufwerk nicht angeschlossen, oder außerhalb der App verschoben/gelöscht.</div>' : ''}
      ${ferr && !isGone ? `<div class="ferr">${esc(ferr)}</div>` : ''}
      ${!f.keep && !isGone && !isMissing && gi >= 0 ? `<button class="keepbtn" onclick='setKeep(${gi}, ${JSON.stringify(f.path).replace(/'/g,"&#39;")})'>Diese Version behalten</button>` : ''}</div>
    <div class="acts">${isGone ? (f.new ? `<button onclick='api("/api/reveal",{path:${J(f.new)}})'>Im Finder (neu)</button>` : '') : isMissing ? '' :
      `<button onclick='api("/api/open",{path:${JSON.stringify(f.path).replace(/'/g,"&#39;")}})'>▶︎ Abspielen</button>
       <button onclick='api("/api/reveal",{path:${JSON.stringify(f.path).replace(/'/g,"&#39;")}})'>Im Finder</button>`}</div>
  </div>`;
}
function renderResult(keepScroll){
  const el = $('results');
  if (!R || !R.groups) { el.innerHTML = ''; return }
  const waste = R.groups.reduce((a,g) => a + g.files.filter(f => !f.keep).reduce((b,f)=>b+f.size,0), 0);
  const nd = R.groups.reduce((a,g) => a + g.files.length - 1, 0);
  const nMoved = R.groups.reduce((a,g) => a + g.files.filter(f => f.status === 'verschoben').length, 0);
  const nMiss = R.groups.reduce((a,g) => a + g.files.filter(f => f.status === 'fehlt').length, 0);
  const sd = R.stand;
  let h = `<div class="card ${R.vorlaeufig ? 'prelim' : ''}"><h2>${R.vorlaeufig ? 'Vorläufiges Ergebnis' : 'Ergebnis'}</h2>`;
  if (R.vorlaeufig) h += `<div class="hint" style="margin:0 0 12px">⏳ <b>Vorläufig:</b> Nur ${num(sd.analysiert)} von ${num(sd.gesamt)} Videos
    sind berücksichtigt, ${num(sd.offen)} sind noch nicht analysiert. Weitere Dubletten können dazukommen, und bestehende Gruppen
    können noch wachsen. Mit „Weiter analysieren & Dubletten suchen“ geht es dort weiter, wo die Analyse aufgehört hat.</div>`;
  h += `<div class="summary">
    <div><b>${R.videos}</b>Videos verglichen</div><div><b>${R.groups.length}</b>Dubletten-Gruppen</div>
    <div><b>${nd}</b>überzählige Dateien</div><div><b>${size(waste)}</b>einsparbar</div>
    ${nMoved ? `<div><b style="color:var(--ok)">${num(nMoved)}</b>schon verschoben</div>` : ''}
    ${nMiss ? `<div><b style="color:var(--red)">${num(nMiss)}</b>nicht gefunden</div>` : ''}</div>
    ${nMiss ? `<div class="hint" style="margin:0 0 10px">⚠️ ${num(nMiss)} Dateien sind am gespeicherten Ort nicht vorhanden. Meist ist ein externes Laufwerk nicht angeschlossen. Sie werden beim Verschieben übersprungen.</div>` : ''}
    <div class="dir">Stand: ${new Date(R.mtime*1000).toLocaleString('de-DE')} · Grün = beste Version (Auflösung ohne Balken, dann Länge, Bitrate)</div></div>`;
  if (!R.groups.length) h += '<div class="card empty">Keine Dubletten gefunden 🎉</div>';
  else {
    h += `<div class="toolbar">
      <button onclick="selAll(true)">Alle Dubletten auswählen (alle Gruppen)</button>
      <button onclick="selAll(false)">Auswahl aufheben</button>
      <button class="primary" id="moveBtn" onclick="move()">Auswahl verschieben nach…</button>
      <button onclick="undo()">↶ Rückgängig</button>
      <span class="sel" id="selInfo"></span></div>`;
    R.groups.slice(0, shown).forEach((g, gi) => {
      const w = g.files.filter(f => !f.keep).reduce((b,f)=>b+f.size,0);
      h += `<div class="group"><div class="ghead">Gruppe ${gi+1}<span>${g.files.length} Dateien · einsparbar ${size(w)}</span></div>
        ${g.files.slice().sort((a,b)=>b.keep-a.keep).map(f => fileRow(f, gi)).join('')}</div>`;
    });
    if (R.groups.length > shown)
      h += `<div class="row" style="justify-content:center"><button onclick="shown+=50;renderResult(true)">
        Weitere ${Math.min(50, R.groups.length-shown)} von ${R.groups.length-shown} Gruppen anzeigen</button></div>`;
  }
  if (R.parts && R.parts.length) {
    h += `<details><summary>${R.parts.length} Ausschnitte / Teile (kürzeres Video steckt im längeren – wird nicht verschoben)</summary>`;
    R.parts.forEach(p => {
      const [s, l, c] = p.ca >= p.cb ? [p.a, p.b, p.ca] : [p.b, p.a, p.cb];
      h += `<div class="group"><div class="ghead">${Math.round(c*100)} % enthalten</div>
        ${fileRow({...s, keep:true, sim:c}, -1).replace('class="tag best">behalten','class="tag">Ausschnitt')}
        ${fileRow({...l, keep:true, sim:1}, -1).replace('class="tag best">behalten','class="tag">Gesamtvideo')}</div>`;
    });
    h += '</details>';
  }
  const y = window.scrollY; el.innerHTML = h; if (keepScroll) window.scrollTo(0, y);
  if (R.groups.length) updSel();
}
function selAll(on){
  unsel.clear();
  if (!on) R.groups.forEach(g => g.files.forEach(f => { if (movable(f)) unsel.add(f.path) }));
  document.querySelectorAll('.mv').forEach(c => c.checked = on); updSel() }
async function move(){
  const it = selItems();
  if (!it.length) return;
  const bytes = it.reduce((a, i) => a + i.size, 0);
  const groups = new Set(it.map(i => i.gi)).size, hidden = it.filter(i => i.gi >= shown).length;
  if (!confirm(`${num(it.length)} Dateien (${size(bytes)}) aus ${num(groups)} Gruppen verschieben?`
    + (hidden ? `\n\nAchtung: ${num(hidden)} davon stehen in Gruppen, die du noch nicht angesehen hast.` : '')
    + `\n\nIm nächsten Schritt wählst du den Zielordner. Liegt er auf einem anderen Laufwerk, wird jede Datei kopiert und danach gelöscht – das kann dauern.`)) return;
  try {
    const r = await api('/api/move', {items: it.map(({path, group, keep}) => ({path, group, keep}))});
    if (r.cancelled) return;
    wasMoving = true; poll();
  } catch(e){ alert(e.message) }
}
async function stopMove(){ await api('/api/move_stop', {}); toast('Wird nach der aktuellen Datei angehalten …') }
async function dismissMove(){ await api('/api/move_dismiss', {}); LM = null; failMap.clear(); renderMove(); renderResult(true) }
function renderMove(){
  const el = $('moveCard'), J = x => JSON.stringify(x).replace(/'/g,"&#39;");
  if (MV && MV.running) {
    const pct = MV.bytes_total ? MV.bytes_done / MV.bytes_total * 100 : (MV.total ? MV.done / MV.total * 100 : 0);
    const el_t = Date.now()/1000 - MV.started;
    const eta = MV.bytes_done > 0 && MV.bytes_done < MV.bytes_total ? el_t * (MV.bytes_total / MV.bytes_done - 1) : null;
    el.className = 'card'; el.hidden = false;
    el.innerHTML = `<div class="row"><div class="phase" style="flex:1">Verschiebe Dubletten …</div>
      <button class="danger" onclick="stopMove()">Anhalten</button></div>
      <div class="bar"><div style="width:${pct.toFixed(1)}%"></div></div>
      <div class="pinfo"><span>${num(MV.done)} von ${num(MV.total)} Dateien · ${size(MV.bytes_done)} von ${size(MV.bytes_total)}
        ${MV.moved_count ? ` · <span style="color:var(--ok)">✓ ${num(MV.moved_count)}</span>` : ''}
        ${MV.failed_count ? ` · <span style="color:var(--red)">✗ ${num(MV.failed_count)}</span>` : ''}</span>
        <span>${eta != null ? 'Restzeit ca. ' + dur(eta) + ' · ' : ''}läuft seit ${dur(el_t)}</span></div>
      <div class="cur">▸ ${esc(MV.file || '')}</div>
      <div class="dir" style="margin-top:4px">Ziel: ${esc(MV.target || '')}</div>`;
    $('hdr').textContent = `${Math.round(pct)} %`;
    if ($('moveBtn')) $('moveBtn').disabled = true;
    return;
  }
  if (!LM) { el.hidden = true; return }
  const ok = LM.moved_count || 0, bad = LM.failed_count || 0;
  el.className = 'card ' + (bad ? 'mvbad' : 'mvok'); el.hidden = false;
  let h = `<div class="row"><h2 style="flex:1;margin:0">${bad ? '⚠️' : '✓'} Letztes Verschieben${LM.cancelled ? ' (angehalten)' : ''}</h2>
    <button onclick="dismissMove()" title="Bericht ausblenden">✕</button></div>
    <div class="summary" style="margin-top:10px">
      <div><b style="color:var(--ok)">${num(ok)}</b>erfolgreich verschoben</div>
      <div><b style="color:${bad ? 'var(--red)' : 'inherit'}">${num(bad)}</b>fehlgeschlagen</div>
      ${LM.cancelled ? `<div><b>${num((LM.total||0) - (LM.done||0))}</b>nicht mehr versucht</div>` : ''}</div>
    <div class="dir">${LM.finished ? new Date(LM.finished*1000).toLocaleString('de-DE') + ' · ' : ''}Ziel: ${esc(LM.target || '')}</div>
    <div class="row" style="margin-top:10px">
      ${LM.target ? `<button onclick='api("/api/open",{path:${J(LM.target)}})'>Zielordner öffnen</button>` : ''}
      ${LM.log ? `<button onclick='api("/api/reveal",{path:${J(LM.log)}})'>Protokoll (verschoben.csv) zeigen</button>` : ''}
      ${ok ? '<button onclick="undo()">↶ Rückgängig</button>' : ''}</div>`;
  if (bad) {
    const reasons = {};
    LM.failed.forEach(f => reasons[f.error] = (reasons[f.error] || 0) + 1);
    h += `<div class="hint" style="background:color-mix(in srgb,var(--red) 10%,transparent)"><b>Gründe:</b><br>` +
      Object.entries(reasons).sort((a,b) => b[1]-a[1]).map(([e,n]) => `${num(n)} × ${esc(e)}`).join('<br>') + '</div>';
    h += `<details><summary>Alle ${num(bad)} fehlgeschlagenen Dateien anzeigen</summary><ul class="flist">` +
      LM.failed.map(f => `<li><b>${esc(base(f.path) || '–')}</b><div class="dir">${esc(dirn(f.path))}</div><div class="ferr">${esc(f.error)}</div></li>`).join('') +
      (bad > LM.failed.length ? `<li class="dir">… und ${num(bad - LM.failed.length)} weitere</li>` : '') + '</ul></details>';
  }
  el.innerHTML = h;
}
async function undo(){
  if (!confirm('Letztes Verschieben rückgängig machen? Die Dateien wandern an ihren alten Ort zurück.')) return;
  try {
    const r = await api('/api/undo', {});
    if (r.failed && r.failed.length) alert(`${r.back} Dateien zurückverschoben, ${r.failed.length} nicht:\n\n` +
      r.failed.slice(0, 15).map(f => `• ${base(f.path)}: ${f.error}`).join('\n'));
    else toast(`${r.back} Dateien zurückverschoben`, 5000);
    loadResult(true); poll();
  } catch(e){ alert(e.message) }
}
poll(true);
</script></body></html>"""


# --------------------------------------------------------------------------

def already_running():
    try:
        port = int(open(PORTFILE).read().strip())
        with socket.create_connection(("127.0.0.1", port), timeout=0.5) as s:
            s.sendall(b"GET /ping HTTP/1.0\r\n\r\n")
            if b"video-dubletten" in s.recv(1024):
                return port
    except Exception:
        pass
    return None


def open_window(url):
    chrome = "/Applications/Google Chrome.app"
    if sys.platform == "darwin":
        if os.path.exists(chrome):
            subprocess.Popen(["open", "-na", chrome, "--args", f"--app={url}",
                              "--window-size=1150,900"])
        else:
            subprocess.Popen(["open", url])
    else:
        import webbrowser
        webbrowser.open(url)


def main():
    if not os.path.exists(CLI):
        sys.exit("video_dubletten.py fehlt im selben Ordner wie dieses Programm.")
    port = already_running()
    if port:
        # läuft schon: nur ein weiteres Fenster öffnen
        open_window(f"http://127.0.0.1:{port}/")
        return
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    with open(PORTFILE, "w") as f:
        f.write(str(port))
    url = f"http://127.0.0.1:{port}/"
    print(f"Video-Dubletten läuft auf {url}  (Beenden: Fenster schließen oder Ctrl+C)")
    # --kein-fenster oder VIDEO_DUBLETTEN_KEIN_FENSTER=1: nur Server (für automatische Tests)
    if "--kein-fenster" not in sys.argv and not os.environ.get("VIDEO_DUBLETTEN_KEIN_FENSTER"):
        open_window(url)

    def watchdog():
        # beendet sich, wenn das Fenster ~45 s geschlossen ist und nichts läuft
        while True:
            time.sleep(5)
            if not JOB.running and time.time() - LAST_PING > 45:
                srv.shutdown()
                return
    threading.Thread(target=watchdog, daemon=True).start()
    refresh_status()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        stop_job()
    finally:
        try:
            os.remove(PORTFILE)
        except OSError:
            pass


if __name__ == "__main__":
    main()
