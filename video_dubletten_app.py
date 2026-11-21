#!/usr/bin/env python3
"""
Video-Dubletten – Mac-Oberfläche für video_dubletten.py

Startet einen kleinen lokalen Server (nur 127.0.0.1) und öffnet die Oberfläche
als eigenes Fenster (Chrome-App-Modus) bzw. im Standardbrowser.
video_dubletten.py muss im selben Ordner liegen.

Start:  python3 video_dubletten_app.py
"""

import csv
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

    def snapshot(self):
        with self.lock:
            return {k: getattr(self, k) for k in (
                "running", "phase", "done", "total", "bytes_done", "bytes_total", "found",
                "cached", "eta", "file", "message", "started")} | {
                "errors": self.errors[-50:], "error_count": len(self.errors), "log": self.log[-12:]}


JOB = Job()
LAST_PING = time.time()


def run_job(settings):
    cmd = [sys.executable, "-u", CLI, *settings["folders"],
           "--db", os.path.join(SUPPORT, "cache.db"),
           "--bericht", os.path.join(SUPPORT, "dubletten.html"),
           "--kein-html", "--json-fortschritt", "--ergebnis-json", RESULT + ".neu",
           "--schwelle", str(settings["schwelle"]), "--min-mb", str(settings["min_mb"])]
    if settings.get("schnell"):
        cmd.append("--schnell")
    with JOB.lock:
        JOB.reset()
        JOB.running, JOB.phase, JOB.started = True, "suche", time.time()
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
            JOB.message = "Abgebrochen – bisher analysierte Videos sind gespeichert."
        else:
            JOB.phase = "fehler"
            JOB.message = "\n".join(JOB.log[-6:]) or f"Fehlercode {rc}"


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


def move_files(items, target):
    """items: [{path, group, keep}] -> verschiebt nach target/Gruppe_NNNN/"""
    os.makedirs(target, exist_ok=True)
    log_path = os.path.join(target, "verschoben.csv")
    new = not os.path.exists(log_path)
    moved, failed = [], []
    with open(log_path, "a", newline="", encoding="utf-8") as log:
        w = csv.writer(log, delimiter=";")
        if new:
            w.writerow(["alt", "neu", "behalten_in_gruppe"])
        for it in items:
            src = it["path"]
            if not os.path.exists(src):
                failed.append({"path": src, "error": "nicht mehr vorhanden"})
                continue
            gdir = os.path.join(target, f"Gruppe_{int(it['group']):04d}")
            os.makedirs(gdir, exist_ok=True)
            stem, ext = os.path.splitext(os.path.basename(src))
            dst, n = os.path.join(gdir, stem + ext), 1
            while os.path.exists(dst):
                dst = os.path.join(gdir, f"{stem}_{n}{ext}")
                n += 1
            try:
                shutil.move(src, dst)
                w.writerow([src, dst, it.get("keep", "")])
                log.flush()
                moved.append(src)
            except Exception as e:
                failed.append({"path": src, "error": str(e)})
    return moved, failed, log_path


def undo_moves(log_path):
    with open(log_path, encoding="utf-8") as f:
        rows = list(csv.reader(f, delimiter=";"))[1:]
    back = 0
    for old, new, *_ in reversed(rows):
        if os.path.exists(new) and not os.path.exists(old):
            os.makedirs(os.path.dirname(old), exist_ok=True)
            shutil.move(new, old)
            back += 1
    os.rename(log_path, log_path + f".rueckgaengig_{int(time.time())}")
    return back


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
            return self.send(200, {"job": JOB.snapshot(), "settings": load_settings(),
                                   "has_result": os.path.exists(RESULT)})
        if u.path == "/api/result":
            if not os.path.exists(RESULT):
                return self.send(200, {})
            with open(RESULT, encoding="utf-8") as f:
                res = json.load(f)
            res["mtime"] = os.path.getmtime(RESULT)
            for g in res.get("groups", []):
                for fl in g["files"]:
                    fl["exists"] = os.path.exists(fl["path"])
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
            return self.send(200, s)
        if path == "/api/volumes":
            return self.send(200, {"volumes": volumes()})
        if path == "/api/settings":
            for k in ("folders", "schwelle", "schnell", "min_mb"):
                if k in data:
                    s[k] = data[k]
            save_settings(s)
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
            threading.Thread(target=run_job, args=(s,), daemon=True).start()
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
            moved, failed, log = move_files(data["items"], target)
            s["last_log"] = log
            save_settings(s)
            return self.send(200, {"moved": moved, "failed": failed, "log": log, "target": target})
        if path == "/api/reset":
            if JOB.running:
                return self.send(409, {"error": "Bitte zuerst die laufende Suche abbrechen."})
            level = data.get("level", "ergebnis")
            for f in (RESULT, RESULT + ".neu"):
                if os.path.exists(f):
                    os.remove(f)
            if level in ("alles", "cache"):
                keep_log = load_settings().get("last_log")   # "Rückgängig" soll weiter gehen
                if os.path.exists(SETTINGS):
                    os.remove(SETTINGS)
                if keep_log:
                    s2 = load_settings(); s2["last_log"] = keep_log; save_settings(s2)
                shutil.rmtree(os.path.join(SUPPORT, "thumbs"), ignore_errors=True)
                os.makedirs(os.path.join(SUPPORT, "thumbs"), exist_ok=True)
            if level == "cache":
                for f in ("cache.db", "dubletten.csv", "dubletten.html"):
                    fp = os.path.join(SUPPORT, f)
                    if os.path.exists(fp):
                        os.remove(fp)
            with JOB.lock:
                JOB.reset()
            return self.send(200, {"ok": True, "settings": load_settings()})
        if path == "/api/undo":
            log = s.get("last_log")
            if not log or not os.path.exists(log):
                return self.send(400, {"error": "Nichts zum Rückgängigmachen."})
            back = undo_moves(log)
            s["last_log"] = None
            save_settings(s)
            return self.send(200, {"back": back})
        return self.send(404, {"error": "not found"})


# --------------------------------------------------------------------------
# Oberfläche
# --------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Video-Dubletten</title>
<link rel="icon" href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAABmJLR0QA/wD/AP+gvaeTAAAMSElEQVR4nO2be3BU13nAf/exy2q1SEhYPGxjMDaJMcYxxMQGxgnjOIYmNfYEiNu6NDOZzLhTu+m0dZIynXGUPzppO5380XaSFreTNsXGwaSu7TQOMSY2bzvGBowCFsaACDGSQFppH1rt3nO+/nH3cXfv3tXuGrvMRB9z2P3O+c453/t8594VTMIkTMIkTMJvLxjNTNqwbZs1/txbdybSmXvRMk+QGSChy89eLTByBsYApnEm2hrdsezG0MHu7m7d8CqNEG/Y0B0eVvGHs1nnG45S1za62YcJlm2dC9v2393QtXDz5s0P5+qdV7cC7n9o083DI6Pbc45a2DSXHwFYttXTMbVt/Qtbv3OiHvq6FLDm9/7is4mRsWe01h0fmMOPAEzTHG6Lta5/8Zl/2DUR7YQKuP+hTTcPXhree6UJP++6Wax98E4is8JYtolyNGP9WZ5/+gBn+/oxTXN4ekfHiok8oaYCNmzoDp9PXjisHOeKcvvf/6O7mb48xgu5nSRUstg/1W7j/tDdDO5PsvWHu7BD1rFF1y5dWisnWLU26rph0SPZ8ezGy8z/B4Iv/cEqUstHeD69k4waR2sptoyT4XD2OFfPvYrF7Qs4duT0jGT60vunT/7yjaD1zKCBDdu2Wdls9uuIcKW0WV0dzF7ZwcuJg+QcHdh2Jg9w7V3TmdnVQSaX/avu7u5AOe2ggcTWfcudnFP9qBNBatrp8oJhuJG6+v5lvJDehcoJKzuW8Ojch4pjLlvCP53dwv7hwzyf2sXqtcv4zyd2XHewJ34HcKDa2sEKyIzdW03MiJ1l9Y1Jro6NI1IxXkBFe757PqUabUBf/vu4A68NttMTjzFzXgdnkr8B4GTiLC8NHsA2SlHsiOLdRB85x+FM8jzr569GEJKJ9OqGFaC1nitSXlhZhsOmlRe4dcU9xObcTvydnYye2k3norXErrud+PE8fstaYnPz+MnddN6ax3/1EqO9e+j8xH3E5i0jfuwlRt/ZQ+eS+4hdfzvxYzsZPZHH599O/O2fM3p8NytnjLL5xCyUqVGOy1Nf8gLfS24NYh8ANUUjonFEzQ2iCVQAWs/EY2ER4ROzU1zblib1m6M4qWEyF98FgdT5PD7owZN5XEPq3GGc5CUyA/nxviM4iSEy/e8CFbiG1NkjLv2FkwAYWvid2UNkcgZKuSG4pGMhX71+HYbnIBOEfzv9Y94aPg6GgZkzQARDy+yGFaBEIl4XF62Y1wk3XTMV5BJkLkErEI2CDMDYQDmeHoAo0BIFuQiJixABZkaBAUgMQAsQibj0IwMwBZiZx4cGIAR0tQLQGYUnj/Zxyy03cDjRy+hYkl+nLlSc5MLoWAInp7mt/WOcOnIOEUGJRJrwACmLcS2CZSrCllmKUdEglgeviHVfv8p/mnXQeveAsCX87//s4bGVX+ZwvJee4VN8a/h71YUybNa1fY7v/uQpVwYdnLIDjwfBjR9vQwQ0oHUp0QU1XdGKwtdDWxC8fI/hkSQ7ntzP1+ZsBG3iONrX0CZfm7ORHVv2ER9NurwTfEkM9oDC+evFNcGCB1oxQPA6rF5JawC7X30LUZq/eehRfjqyl31Dx8g4aSJ2lLumL2bN1JX8bMte9u87imWF/HLUqwCR8hBwv0ttq/uYrmH1QIUEKFi7PJhWiL17j/LmoePcfc8dfHPpHxKJhsikspzY8x5/+/ITpMdymJZd5N93XNejAK21TwGivC46kRVVgIB1WL0arccohmkxNq54/rlXefbHO/MEBpYdwrJDGKZVnr90MyGAuEwV0XyAXi6rEyB8EG2BB9HFzG9ZNpZVIYJUTqIKXo8CqoWAnkiwkvBapJgrm7a6p+WygtYKDLOs/HXBxf39XqU0qABB4y2FJf+vegiUW31cTJ4y1/CrtiWMOmGS4w6mQEvLFBBFKpUDgdaWMGhhKO3eVjsjYbQW4mM50NARDaO0MJrKocPCgo0RtBaGU+MAdESnoDXER3NkUhdxenahRyprA5o7BdzkWeEBE8U64Cjhh/ZqdsY+x19/+nqUwKYXT9IWsXls1fVogW/+pJe2KTbf+Ox8lMDXn+ulPWLzJ/fORwv85bMu/sgad/zPt/cyrcXm2787Hy3Cn/2ol7YWm2+vvQGthT/d2ks4EiP0qQdJvbIZyY75ZAmCwAcit61Y/0rOyX2mgGut2Hhrlk2fkapWL6SM9Lji0WmP02/OoCNi42hIpF2LT22xEQ3xMQc0TGux0QqGMy4+vcWlH047roXz8+PpHJZAe9Slj6cdEJgWzdOnnCIPmUP/TbbvTQyjVOKE7NCrh/dvX9WQB2jKTwFEEC3lRQ0VChAh5wj27IVMDV1FTtx5MXFrJ5Wni+WLs2w+nFoLzGu3v3VaHhe3Io21e3CBaJtLV8RjnvCLXeXyaUqZLEFQIwlWC4F8NRiQqArDKv+JFrcKLSTGvIClRFk6Vov9RRrPPp55XjpVsTbFZycaxCiTpWEFVCuEgvNAiSlR7uMptBSZKjBeVWAP8yWlSDleoQQkL3wV5RXvML4irlEP0MpfB4iANmqc54W5JaF0BZNBSmgPGYyM69IpE+Atqkpfaf98Z6UHaNWEB+APAS2QzQXfBZQWso4uXmoasfpjyyxmx2y++5rD0QFdv9XzHqM8fPg8IFD8hkIATg86nHg/U75qmSBCIqPI3iz+eA9UguvuYQtmtRp8664Q7w1r/n6/Q3+yVHcoj7Iqre5VjKjGQiDwOlyoBIsN4eAF4fyIJ95U9VAQD6O6Mhy0N0SkiBfWaA3Boi6T738+zFeX2Nimm1SLc7TH6lqKY8XE6DFeKW81lQN0WQ4wRMgqm8dfSfPFj09hdkyVqog8mRYYyxo4OSDkUUKA1b19XhZNA2JheOAmi3vmm3zl2RwjaQm0enkiLBwFulyWRhWgEb/rGBaXnKn8y2H3hYTftQStNbd9AexIUNKT6nFcsZSj3SfCW95SJeG9sR5wOgh+q+saWaBGEhR8j8UNME0LI9ziH8MVTmsHQwz/2a39Vi+zngdSOXjtnOYfDzgey9eyOuVJsEKjtd5i1CiEdHDyMIyyp7FetRmGiQMYlVYPDIcSr+MOnI0L39md48xQSWGqQnm1TodqSRBpIgR8cVQPFOaogoAVVq92jOWtt/uMZvsxxaunPbWAeFw+YF6lYpxixVrBV8MKqBrjE2rADXHlEb5G+esV7pm3yy9XPqtXeExlOHiVIVR4QI2nwrWfBzSlAPEnuipJT/nK3zqsXjGvmicUk2BZDmjyMlTzIh00SQRUtfrebyntE8af5X1WD/CgYp5xCnxLGVsNK0AX3gU0qgLRjKXihPC8/KC69fxVnT+uA11de9cWnAKuMj6+dTNJUGqdArUUgJDu66Hjmht5YEkXjhK2vT5AxDZZt7QLRws/OjhAJGSy/pNdKC08daCfFttk3bIZOEp4el8/4ZDJhjtc/Ml9/UQtk3V3zsDRwn/t7qc1ZLJhuTu+5Rf9ADhaGL940h8CNRQQXApDprKkrKchEH/jBZyxdPGdhMrHqeCxnpZSlGlQquTFriU97zRUfr546HV5hDoCufOHyF08Vnyc57nPZIKEDHwktmDRp/8jM579cg0FVQURQassZmwG4Tm3Yk3twNBV4rHyhir5Ll1BV2m8wlredQzF2NB7qP5DhMItGGb5L38ikdAPTh7b85Vq/AaGgIGcbSYHABimjU4Oku7ZUXK/xqOpzs3c/0zTwg5NAcPv8gbSFzQ9UAHRaMuOVCbzeLNMGaaJaYY/RMmrbWrkdyvfMxJrezFoVmAOeOALKw5alnmumTwgZb8hMj6i5r8Giwi2bfV9cc2nfllDbcGwcPGqR0aSiX+uRXOlQ2us9Y9Pvr37X4PGa50CRJd/bHPIsnqa9oL/5xay7aPXTL/732vJOOFPZZcuX31j/8DgAeXoqyaivZLAsqyh6Z1dK46+8bN3atJNtND7vz41dN2cBYfGc9n7tJaWy8rlhwSWZQ61tbet63lz56GJaOv+ufziT957Uzx+aXs2m1v0gTn8ECEcDr3dOX3a+iOvv9xbD/2EHlCAgfdPXVww/74nxIhfUFot1kq3fyBOLzPYIbsvFm3dNO/qzz/82r4fDNY7r6k/menu7jaffu4Xd6QTqdUiap4IMwTCzazVLBiQNQwGDMM63doW2/Hg2lWvN/MnM5MwCZMwCZPw2wz/B8O62C+O8byrAAAAAElFTkSuQmCC">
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
.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#1d1d1f;color:#fff;
padding:10px 18px;border-radius:10px;opacity:0;transition:opacity .3s;pointer-events:none;z-index:9;max-width:80%}
.toast.on{opacity:.95}
</style></head><body>
<header><h1><img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAABmJLR0QA/wD/AP+gvaeTAAAMSElEQVR4nO2be3BU13nAf/exy2q1SEhYPGxjMDaJMcYxxMQGxgnjOIYmNfYEiNu6NDOZzLhTu+m0dZIynXGUPzppO5380XaSFreTNsXGwaSu7TQOMSY2bzvGBowCFsaACDGSQFppH1rt3nO+/nH3cXfv3tXuGrvMRB9z2P3O+c453/t8594VTMIkTMIkTMJvLxjNTNqwbZs1/txbdybSmXvRMk+QGSChy89eLTByBsYApnEm2hrdsezG0MHu7m7d8CqNEG/Y0B0eVvGHs1nnG45S1za62YcJlm2dC9v2393QtXDz5s0P5+qdV7cC7n9o083DI6Pbc45a2DSXHwFYttXTMbVt/Qtbv3OiHvq6FLDm9/7is4mRsWe01h0fmMOPAEzTHG6Lta5/8Zl/2DUR7YQKuP+hTTcPXhree6UJP++6Wax98E4is8JYtolyNGP9WZ5/+gBn+/oxTXN4ekfHiok8oaYCNmzoDp9PXjisHOeKcvvf/6O7mb48xgu5nSRUstg/1W7j/tDdDO5PsvWHu7BD1rFF1y5dWisnWLU26rph0SPZ8ezGy8z/B4Iv/cEqUstHeD69k4waR2sptoyT4XD2OFfPvYrF7Qs4duT0jGT60vunT/7yjaD1zKCBDdu2Wdls9uuIcKW0WV0dzF7ZwcuJg+QcHdh2Jg9w7V3TmdnVQSaX/avu7u5AOe2ggcTWfcudnFP9qBNBatrp8oJhuJG6+v5lvJDehcoJKzuW8Ojch4pjLlvCP53dwv7hwzyf2sXqtcv4zyd2XHewJ34HcKDa2sEKyIzdW03MiJ1l9Y1Jro6NI1IxXkBFe757PqUabUBf/vu4A68NttMTjzFzXgdnkr8B4GTiLC8NHsA2SlHsiOLdRB85x+FM8jzr569GEJKJ9OqGFaC1nitSXlhZhsOmlRe4dcU9xObcTvydnYye2k3norXErrud+PE8fstaYnPz+MnddN6ax3/1EqO9e+j8xH3E5i0jfuwlRt/ZQ+eS+4hdfzvxYzsZPZHH599O/O2fM3p8NytnjLL5xCyUqVGOy1Nf8gLfS24NYh8ANUUjonFEzQ2iCVQAWs/EY2ER4ROzU1zblib1m6M4qWEyF98FgdT5PD7owZN5XEPq3GGc5CUyA/nxviM4iSEy/e8CFbiG1NkjLv2FkwAYWvid2UNkcgZKuSG4pGMhX71+HYbnIBOEfzv9Y94aPg6GgZkzQARDy+yGFaBEIl4XF62Y1wk3XTMV5BJkLkErEI2CDMDYQDmeHoAo0BIFuQiJixABZkaBAUgMQAsQibj0IwMwBZiZx4cGIAR0tQLQGYUnj/Zxyy03cDjRy+hYkl+nLlSc5MLoWAInp7mt/WOcOnIOEUGJRJrwACmLcS2CZSrCllmKUdEglgeviHVfv8p/mnXQeveAsCX87//s4bGVX+ZwvJee4VN8a/h71YUybNa1fY7v/uQpVwYdnLIDjwfBjR9vQwQ0oHUp0QU1XdGKwtdDWxC8fI/hkSQ7ntzP1+ZsBG3iONrX0CZfm7ORHVv2ER9NurwTfEkM9oDC+evFNcGCB1oxQPA6rF5JawC7X30LUZq/eehRfjqyl31Dx8g4aSJ2lLumL2bN1JX8bMte9u87imWF/HLUqwCR8hBwv0ttq/uYrmH1QIUEKFi7PJhWiL17j/LmoePcfc8dfHPpHxKJhsikspzY8x5/+/ITpMdymJZd5N93XNejAK21TwGivC46kRVVgIB1WL0arccohmkxNq54/rlXefbHO/MEBpYdwrJDGKZVnr90MyGAuEwV0XyAXi6rEyB8EG2BB9HFzG9ZNpZVIYJUTqIKXo8CqoWAnkiwkvBapJgrm7a6p+WygtYKDLOs/HXBxf39XqU0qABB4y2FJf+vegiUW31cTJ4y1/CrtiWMOmGS4w6mQEvLFBBFKpUDgdaWMGhhKO3eVjsjYbQW4mM50NARDaO0MJrKocPCgo0RtBaGU+MAdESnoDXER3NkUhdxenahRyprA5o7BdzkWeEBE8U64Cjhh/ZqdsY+x19/+nqUwKYXT9IWsXls1fVogW/+pJe2KTbf+Ox8lMDXn+ulPWLzJ/fORwv85bMu/sgad/zPt/cyrcXm2787Hy3Cn/2ol7YWm2+vvQGthT/d2ks4EiP0qQdJvbIZyY75ZAmCwAcit61Y/0rOyX2mgGut2Hhrlk2fkapWL6SM9Lji0WmP02/OoCNi42hIpF2LT22xEQ3xMQc0TGux0QqGMy4+vcWlH047roXz8+PpHJZAe9Slj6cdEJgWzdOnnCIPmUP/TbbvTQyjVOKE7NCrh/dvX9WQB2jKTwFEEC3lRQ0VChAh5wj27IVMDV1FTtx5MXFrJ5Wni+WLs2w+nFoLzGu3v3VaHhe3Io21e3CBaJtLV8RjnvCLXeXyaUqZLEFQIwlWC4F8NRiQqArDKv+JFrcKLSTGvIClRFk6Vov9RRrPPp55XjpVsTbFZycaxCiTpWEFVCuEgvNAiSlR7uMptBSZKjBeVWAP8yWlSDleoQQkL3wV5RXvML4irlEP0MpfB4iANmqc54W5JaF0BZNBSmgPGYyM69IpE+Atqkpfaf98Z6UHaNWEB+APAS2QzQXfBZQWso4uXmoasfpjyyxmx2y++5rD0QFdv9XzHqM8fPg8IFD8hkIATg86nHg/U75qmSBCIqPI3iz+eA9UguvuYQtmtRp8664Q7w1r/n6/Q3+yVHcoj7Iqre5VjKjGQiDwOlyoBIsN4eAF4fyIJ95U9VAQD6O6Mhy0N0SkiBfWaA3Boi6T738+zFeX2Nimm1SLc7TH6lqKY8XE6DFeKW81lQN0WQ4wRMgqm8dfSfPFj09hdkyVqog8mRYYyxo4OSDkUUKA1b19XhZNA2JheOAmi3vmm3zl2RwjaQm0enkiLBwFulyWRhWgEb/rGBaXnKn8y2H3hYTftQStNbd9AexIUNKT6nFcsZSj3SfCW95SJeG9sR5wOgh+q+saWaBGEhR8j8UNME0LI9ziH8MVTmsHQwz/2a39Vi+zngdSOXjtnOYfDzgey9eyOuVJsEKjtd5i1CiEdHDyMIyyp7FetRmGiQMYlVYPDIcSr+MOnI0L39md48xQSWGqQnm1TodqSRBpIgR8cVQPFOaogoAVVq92jOWtt/uMZvsxxaunPbWAeFw+YF6lYpxixVrBV8MKqBrjE2rADXHlEb5G+esV7pm3yy9XPqtXeExlOHiVIVR4QI2nwrWfBzSlAPEnuipJT/nK3zqsXjGvmicUk2BZDmjyMlTzIh00SQRUtfrebyntE8af5X1WD/CgYp5xCnxLGVsNK0AX3gU0qgLRjKXihPC8/KC69fxVnT+uA11de9cWnAKuMj6+dTNJUGqdArUUgJDu66Hjmht5YEkXjhK2vT5AxDZZt7QLRws/OjhAJGSy/pNdKC08daCfFttk3bIZOEp4el8/4ZDJhjtc/Ml9/UQtk3V3zsDRwn/t7qc1ZLJhuTu+5Rf9ADhaGL940h8CNRQQXApDprKkrKchEH/jBZyxdPGdhMrHqeCxnpZSlGlQquTFriU97zRUfr546HV5hDoCufOHyF08Vnyc57nPZIKEDHwktmDRp/8jM579cg0FVQURQassZmwG4Tm3Yk3twNBV4rHyhir5Ll1BV2m8wlredQzF2NB7qP5DhMItGGb5L38ikdAPTh7b85Vq/AaGgIGcbSYHABimjU4Oku7ZUXK/xqOpzs3c/0zTwg5NAcPv8gbSFzQ9UAHRaMuOVCbzeLNMGaaJaYY/RMmrbWrkdyvfMxJrezFoVmAOeOALKw5alnmumTwgZb8hMj6i5r8Giwi2bfV9cc2nfllDbcGwcPGqR0aSiX+uRXOlQ2us9Y9Pvr37X4PGa50CRJd/bHPIsnqa9oL/5xay7aPXTL/732vJOOFPZZcuX31j/8DgAeXoqyaivZLAsqyh6Z1dK46+8bN3atJNtND7vz41dN2cBYfGc9n7tJaWy8rlhwSWZQ61tbet63lz56GJaOv+ufziT957Uzx+aXs2m1v0gTn8ECEcDr3dOX3a+iOvv9xbD/2EHlCAgfdPXVww/74nxIhfUFot1kq3fyBOLzPYIbsvFm3dNO/qzz/82r4fDNY7r6k/menu7jaffu4Xd6QTqdUiap4IMwTCzazVLBiQNQwGDMM63doW2/Hg2lWvN/MnM5MwCZMwCZPw2wz/B8O62C+O8byrAAAAAElFTkSuQmCC" style="width:26px;height:26px;vertical-align:-6px;margin-right:6px">Video-Dubletten</h1><span id="hdr" class="cur"></span></header>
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

<section id="results"></section>
</main>
<div class="toast" id="toast"></div>

<script>
const T = "__TOKEN__";
let S = {}, R = null, shown = 50, gone = new Set(), lastPhase = null;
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
async function start(){ try { await api('/api/start', {}); gone.clear(); poll(true) } catch(e){ alert(e.message) } }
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
  $('phase').textContent = PH[j.phase] || j.phase;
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
  } else if (j.phase === 'fertig') { pct = 100; left = 'Analyse abgeschlossen' }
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
    if ((lastPhase && lastPhase !== 'fertig' && st.job.phase === 'fertig') || (R === null && st.has_result && !st.job.running)) loadResult();
    lastPhase = st.job.phase;
    timer = setTimeout(poll, st.job.running ? 700 : 4000);
  } catch(e) { timer = setTimeout(poll, 3000) }
}

async function loadResult(){ R = await api('/api/result'); shown = 50; renderResult() }

function selected(){ return [...document.querySelectorAll('.mv:checked')].map(c => c.dataset.path) }
function updSel(){
  const sel = selected(), groups = R?.groups || [];
  let bytes = 0; const set = new Set(sel);
  groups.forEach(g => g.files.forEach(f => { if (set.has(f.path)) bytes += f.size }));
  $('selInfo').textContent = sel.length ? `${sel.length} ausgewählt · ${size(bytes)}` : 'nichts ausgewählt';
  $('moveBtn').disabled = !sel.length;
}
function setKeep(gi, path){
  const g = R.groups[gi], nk = g.files.find(f => f.path === path), ok = g.files.find(f => f.keep);
  if (ok && nk) { ok.sim = nk.sim; nk.sim = 1 }
  g.keep = path; g.files.forEach(f => f.keep = f.path === path);
  renderResult(true);
}
function fileRow(f, gi){
  const isGone = gone.has(f.path) || f.exists === false;
  const tags = [
    f.keep ? '<span class="tag best">behalten</span>' : `<span class="tag dup">Dublette · ${Math.round(f.sim*100)} %</span>`,
    `<span class="tag">${f.width}×${f.height}</span>`, `<span class="tag">${dur(f.duration)}</span>`,
    `<span class="tag">${size(f.size)}</span>`, `<span class="tag">${esc(f.codec)}</span>`,
    f.bitrate ? `<span class="tag">${Math.round(f.bitrate/1000)} kb/s</span>` : '',
    f.area && f.area < 0.92 ? '<span class="tag">schwarze Balken</span>' : ''].join('');
  const q = `/api/thumb?t=${T}&p=${encodeURIComponent(f.path)}&d=${f.duration}`;
  return `<div class="file ${f.keep?'keep':''} ${isGone?'gone':''}">
    <div>${f.keep||isGone ? '' : `<input type="checkbox" class="mv" data-path="${esc(f.path)}" data-g="${gi}" checked onchange="updSel()">`}</div>
    <img loading="lazy" src="${q}" onerror="this.style.visibility='hidden'">
    <div><div class="name">${esc(base(f.path))}</div><div class="dir">${esc(dirn(f.path))}</div>
      <div class="meta">${tags}</div>
      ${!f.keep && !isGone ? `<button class="keepbtn" onclick='setKeep(${gi}, ${JSON.stringify(f.path).replace(/'/g,"&#39;")})'>Diese Version behalten</button>` : ''}</div>
    <div class="acts">${isGone ? '<span class="dir">verschoben</span>' :
      `<button onclick='api("/api/open",{path:${JSON.stringify(f.path).replace(/'/g,"&#39;")}})'>▶︎ Abspielen</button>
       <button onclick='api("/api/reveal",{path:${JSON.stringify(f.path).replace(/'/g,"&#39;")}})'>Im Finder</button>`}</div>
  </div>`;
}
function renderResult(keepScroll){
  const el = $('results');
  if (!R || !R.groups) { el.innerHTML = ''; return }
  const waste = R.groups.reduce((a,g) => a + g.files.filter(f => !f.keep).reduce((b,f)=>b+f.size,0), 0);
  const nd = R.groups.reduce((a,g) => a + g.files.length - 1, 0);
  let h = `<div class="card"><h2>Ergebnis</h2><div class="summary">
    <div><b>${R.videos}</b>Videos verglichen</div><div><b>${R.groups.length}</b>Dubletten-Gruppen</div>
    <div><b>${nd}</b>überzählige Dateien</div><div><b>${size(waste)}</b>einsparbar</div></div>
    <div class="dir">Stand: ${new Date(R.mtime*1000).toLocaleString('de-DE')} · Grün = beste Version (Auflösung ohne Balken, dann Länge, Bitrate)</div></div>`;
  if (!R.groups.length) h += '<div class="card empty">Keine Dubletten gefunden 🎉</div>';
  else {
    h += `<div class="toolbar">
      <button onclick="selAll(true)">Alle Dubletten auswählen</button>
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
function selAll(on){ document.querySelectorAll('.mv').forEach(c => c.checked = on); updSel() }
async function move(){
  const sel = new Set(selected());
  if (!sel.size) return;
  const items = [];
  R.groups.forEach((g, gi) => g.files.forEach(f => { if (sel.has(f.path)) items.push({path:f.path, group:gi+1, keep:g.keep}) }));
  // Achtung: nur die angezeigten Gruppen haben Checkboxen
  try {
    const r = await api('/api/move', {items});
    if (r.cancelled) return;
    r.moved.forEach(p => gone.add(p));
    toast(`${r.moved.length} Dateien nach „${base(r.target)}“ verschoben` + (r.failed.length ? ` · ${r.failed.length} fehlgeschlagen` : ''), 5000);
    renderResult(true);
  } catch(e){ alert(e.message) }
}
async function undo(){
  if (!confirm('Letztes Verschieben rückgängig machen?')) return;
  try { const r = await api('/api/undo', {}); gone.clear(); toast(`${r.back} Dateien zurückverschoben`); loadResult() }
  catch(e){ alert(e.message) }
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
