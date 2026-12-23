#!/usr/bin/env python3
"""La Discoteca server — Pi 5 / Chromebook. Stdlib HTTP, optional yt-dlp/demucs/whisper."""
import json, os, re, sys, time, threading, subprocess, shutil, mimetypes, urllib.request, urllib.parse, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("LA_DISCOTECA_DATA", ROOT / "data"))
DATA.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("PORT", "8765"))
VERSION = "1.1.0"
# GitHub Pages UI origin allowed to call this LAN server (see README: mixed content).
PAGES_ORIGIN = "https://mathurmaster47.github.io"
LOCK = threading.Lock()

STATE = {
    "status": "idle",          # idle|processing|ready|playing|paused|error
    "message": "",
    "song": None,              # {id,title,artist,duration,karaoke,audio_url,lyrics_url}
    "playing": False,
    "position": 0.0,           # seconds, authoritative target for TV
    "position_at": time.time(),
    "volume": 0.8,
    "queue": [],
    "command_seq": 0,
    "command": None,           # {type, value, seq}
    "tv": {"position": 0, "duration": 0, "seen_at": 0},
    "job_seq": 0,
    "deps": {},
}

def deps():
    d = {}
    d["yt_dlp"] = bool(shutil.which("yt-dlp")) or _module("yt_dlp")
    d["demucs"] = _module("demucs")
    d["faster_whisper"] = _module("faster_whisper")
    d["whisper"] = _module("whisper")
    d["ffmpeg"] = bool(shutil.which("ffmpeg"))
    return d

def _module(name):
    try:
        __import__(name); return True
    except Exception:
        return False

STATE["deps"] = deps()

def now_pos():
    if STATE["playing"]:
        return STATE["position"] + (time.time() - STATE["position_at"])
    return STATE["position"]

def set_command(ctype, value=None):
    STATE["command_seq"] += 1
    STATE["command"] = {"type": ctype, "value": value, "seq": STATE["command_seq"]}

def public_state():
    with LOCK:
        s = dict(STATE)
        pos = now_pos()
        dur = (STATE["song"] or {}).get("duration") or 0
        if dur: pos = min(pos, dur)
        s["position"] = round(max(0.0, pos), 2)
        s["queue"] = list(STATE["queue"])
        return s

# ---------------- transliteration (pure python Devanagari -> Roman) ----------------
_VOWELS = {'अ':'a','आ':'aa','इ':'i','ई':'ee','उ':'u','ऊ':'oo','ऋ':'ri','ए':'e','ऐ':'ai','ओ':'o','औ':'au','ऑ':'o'}
_MATRAS = {'ा':'aa','ि':'i','ी':'ee','ु':'u','ू':'oo','ृ':'ri','े':'e','ै':'ai','ो':'o','ौ':'au','ॉ':'o','ं':'n','ँ':'n','ः':'h','्':''}
_CONS = {'क':'k','ख':'kh','ग':'g','घ':'gh','ङ':'ng','च':'ch','छ':'chh','ज':'j','झ':'jh','ञ':'ny',
'ट':'t','ठ':'th','ड':'d','ढ':'dh','ण':'n','त':'t','थ':'th','द':'d','ध':'dh','न':'n','प':'p','फ':'ph','ब':'b','भ':'bh','म':'m',
'य':'y','र':'r','ल':'l','व':'v','श':'sh','ष':'sh','स':'s','ह':'h','ळ':'l','ड़':'r','ढ़':'rh','क़':'q','ख़':'kh','ग़':'g','ज़':'z','फ़':'f'}
_DIGITS = {'०':'0','१':'1','२':'2','३':'3','४':'4','५':'5','६':'6','७':'7','८':'8','९':'9'}

def transliterate(text):
    if not text or not re.search(r'[\u0900-\u097F]', text):
        return ""
    try:
        from indic_transliteration import sanscript
        from indic_transliteration.sanscript import transliterate as _t
        return _t(text, sanscript.DEVANAGARI, sanscript.ITRANS).lower()
    except Exception:
        pass
    out, i, chars = [], 0, list(text)
    while i < len(chars):
        c = chars[i]
        if c in _DIGITS:
            out.append(_DIGITS[c]); i += 1; continue
        if c in _VOWELS:
            out.append(_VOWELS[c]); i += 1; continue
        if c in _CONS:
            base = _CONS[c]
            nxt = chars[i+1] if i + 1 < len(chars) else ''
            if nxt == '्':            # halant: no inherent a
                out.append(base); i += 2; continue
            if nxt in _MATRAS:
                out.append(base + _MATRAS[nxt]); i += 2; continue
            # inherent 'a', dropped at word end (schwa deletion, approximate)
            if nxt == '' or nxt.isspace():
                out.append(base)
            else:
                out.append(base + 'a')
            i += 1; continue
        if c in _MATRAS:
            out.append(_MATRAS[c]); i += 1; continue
        out.append(c); i += 1
    return ''.join(out)

# ---------------- translation (pluggable, no key) ----------------
def translate_lines(lines, target="en"):
    """Default: MyMemory free endpoint. Override with TRANSLATE_URL env
    (GET ?q=..&langpair=xx|en returning {responseData:{translatedText}}).
    Returns list same length; empty strings on failure. TODO: swap provider here."""
    if os.environ.get("LA_DISCOTECA_NO_TRANSLATE"):
        return [""] * len(lines)
    base = os.environ.get("TRANSLATE_URL", "https://api.mymemory.translated.net/get")
    out = []
    for line in lines[:80]:  # cap free-tier usage
        if not line.strip() or not re.search(r'[^\x00-\x7F]', line):
            out.append(""); continue
        try:
            q = urllib.parse.urlencode({"q": line[:450], "langpair": "autodetect|" + target})
            with urllib.request.urlopen(base + "?" + q, timeout=8) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            txt = (data.get("responseData") or {}).get("translatedText", "")
            out.append("" if "MYMEMORY WARNING" in txt.upper() else txt)
        except Exception:
            out.append("")
    out += [""] * (len(lines) - len(out))
    return out

# ---------------- lyrics ----------------
def parse_lrc(lrc):
    lines = []
    for raw in (lrc or "").splitlines():
        m = re.match(r'\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)', raw.strip())
        if m:
            lines.append({"time": int(m.group(1)) * 60 + float(m.group(2)), "text": m.group(3).strip()})
    return [l for l in lines if l["text"]]

def fetch_lrclib(title, artist="", duration=0):
    headers = {"User-Agent": "LaDiscoteca/1.0 (personal karaoke)"}
    def get(url):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    try:
        q = urllib.parse.urlencode({"track_name": title, "artist_name": artist,
                                    **({"duration": int(duration)} if duration else {})})
        data = get("https://lrclib.net/api/get?" + q)
        if data.get("syncedLyrics") or data.get("plainLyrics"):
            return data
    except Exception:
        pass
    try:
        q = urllib.parse.urlencode({"q": (artist + " " + title).strip()})
        results = get("https://lrclib.net/api/search?" + q)
        best = None
        for r in results or []:
            if r.get("syncedLyrics"):
                best = r; break
            if r.get("plainLyrics") and best is None:
                best = r
        return best
    except Exception:
        return None

def enrich_lyrics(lines):
    texts = [l["text"] for l in lines]
    translit = [transliterate(t) for t in texts]
    translated = translate_lines(texts)
    for l, tr, tl in zip(lines, translit, translated):
        l["transliteration"] = tr
        l["translation"] = tl
    return lines

def whisper_lines(audio_path):
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(os.environ.get("WHISPER_MODEL", "tiny"), device="cpu", compute_type="int8")
        segments, _info = model.transcribe(str(audio_path), beam_size=1)
        return [{"time": float(s.start), "text": s.text.strip()} for s in segments if s.text.strip()]
    except Exception:
        pass
    try:
        import whisper
        model = whisper.load_model(os.environ.get("WHISPER_MODEL", "tiny"))
        result = model.transcribe(str(audio_path))
        return [{"time": float(s["start"]), "text": s["text"].strip()}
                for s in result.get("segments", []) if s["text"].strip()]
    except Exception:
        return []

def parse_vtt(path):
    lines, cur_time = [], None
    for raw in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r'(\d+):(\d+):(\d+)\.(\d+)\s*-->', raw)
        if m:
            cur_time = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            continue
        text = re.sub(r'<[^>]+>', '', raw).strip()
        if text and cur_time is not None and text not in ("WEBVTT",) and not text.startswith(("Kind:", "Language:")):
            if not lines or lines[-1]["text"] != text:
                lines.append({"time": float(cur_time), "text": text})
    return lines

# ---------------- processing pipeline ----------------
def yt_id(url):
    m = re.search(r'(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{6,})', url or "")
    return m.group(1) if m else None

def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=kw.get("timeout", 1800))

def process_song(job):
    """job: {url|local_file, karaoke, title?} Runs in background thread."""
    karaoke = job.get("karaoke", True)
    seq = job.get("_seq")
    def stale():
        with LOCK: return seq is not None and seq != STATE["job_seq"]
    try:
        with LOCK:
            STATE["status"] = "processing"; STATE["playing"] = False
            STATE["message"] = "Starting…"
        STATE["deps"] = deps()
        local = job.get("local_file")
        if local:
            src = Path(local)
            if not src.is_file():
                # allow paths relative to data/inbox
                cand = DATA / "inbox" / Path(local).name
                if cand.is_file(): src = cand
                else: raise RuntimeError("Local file not found: " + str(local))
            sid = "local-" + re.sub(r'[^A-Za-z0-9]+', '-', src.stem)[:48]
            title = job.get("title") or src.stem
            artist, duration = "", 0
            folder = DATA / sid; folder.mkdir(exist_ok=True)
            original = folder / ("original" + src.suffix.lower())
            if not original.exists():
                shutil.copyfile(src, original)
        else:
            url = job.get("url", "")
            vid = yt_id(url)
            if not vid:
                raise RuntimeError("That does not look like a YouTube link.")
            sid = vid
            folder = DATA / sid; folder.mkdir(exist_ok=True)
            meta_file = folder / "meta.json"
            title, artist, duration = job.get("title") or vid, "", 0
            original = next((p for p in folder.glob("original.*") if p.suffix in (".mp3", ".m4a", ".wav", ".opus", ".webm", ".ogg")), None)
            if meta_file.exists():
                meta = json.loads(meta_file.read_text())
                title, artist, duration = meta.get("title", title), meta.get("artist", ""), meta.get("duration", 0)
            if original is None:
                if not STATE["deps"]["yt_dlp"]:
                    raise RuntimeError("yt-dlp is not installed on the server. See README (pip install yt-dlp), or upload a local audio file to test.")
                with LOCK: STATE["message"] = "Preparing…"
                cmd = [sys.executable, "-m", "yt_dlp", "-x", "--audio-format", "mp3",
                       "--write-info-json", "--write-auto-subs", "--sub-langs", "en.*,hi.*,es.*",
                       "--sub-format", "vtt", "-o", str(folder / "original.%(ext)s"), url]
                if shutil.which("yt-dlp"):
                    cmd = ["yt-dlp"] + cmd[3:]
                r = run(cmd, timeout=600)
                original = next((p for p in folder.glob("original.*")
                                 if p.suffix in (".mp3", ".m4a", ".wav", ".opus", ".webm")), None)
                if original is None:
                    raise RuntimeError("yt-dlp failed: " + (r.stderr or r.stdout)[-400:])
                info = folder / "original.info.json"
                if info.exists():
                    meta = json.loads(info.read_text())
                    title = meta.get("track") or meta.get("title") or title
                    artist = meta.get("artist") or meta.get("uploader") or ""
                    duration = meta.get("duration") or 0
                    meta_file.write_text(json.dumps({"title": title, "artist": artist, "duration": duration}))

        audio_file = original
        if karaoke:
            instrumental = folder / "instrumental.wav"
            if not instrumental.exists():
                if not STATE["deps"]["demucs"]:
                    raise RuntimeError("Demucs is not installed, so vocals cannot be stripped. Install it (README) or use non-karaoke mode.")
                with LOCK: STATE["message"] = "Preparing… this can take a few minutes"
                outdir = folder / "demucs"
                # htdemucs, two-stems, CPU, segmented to limit RAM on 4GB Pi
                r = run([sys.executable, "-m", "demucs", "--two-stems", "vocals",
                         "-n", os.environ.get("DEMUCS_MODEL", "htdemucs"),
                         "--segment", "7", "-o", str(outdir), str(original)], timeout=3600)
                found = list(outdir.rglob("no_vocals.wav"))
                if not found:
                    raise RuntimeError("Demucs failed: " + (r.stderr or "")[-400:])
                shutil.copyfile(found[0], instrumental)
            audio_file = instrumental

        lyrics_file = folder / "lyrics.json"
        if not lyrics_file.exists():
            with LOCK: STATE["message"] = "Preparing…"
            lines, source = [], "none"
            # Skip LRCLIB for local uploads (filename titles false-match); Whisper still applies.
            rec = None if local else fetch_lrclib(title, artist, duration)
            if rec and rec.get("syncedLyrics"):
                lines, source = parse_lrc(rec["syncedLyrics"]), "lrclib-synced"
            elif rec and rec.get("plainLyrics"):
                lines = [{"time": None, "text": t.strip()} for t in rec["plainLyrics"].splitlines() if t.strip()]
                source = "lrclib-plain"
            if not lines:
                vtts = list(folder.glob("*.vtt"))
                if vtts:
                    lines, source = parse_vtt(vtts[0]), "youtube-transcript"
            if not lines and (STATE["deps"]["faster_whisper"] or STATE["deps"]["whisper"]):
                with LOCK: STATE["message"] = "Preparing…"
                lines, source = whisper_lines(original), "whisper"
            lines = enrich_lyrics(lines)
            lyrics_file.write_text(json.dumps({"source": source, "synced": any(l.get("time") is not None for l in lines),
                                               "lines": lines}, ensure_ascii=False))

        if stale(): return
        song = {"id": sid, "title": title, "artist": artist, "duration": duration,
                "karaoke": karaoke,
                "audio_url": "/audio/" + sid + ("?mode=karaoke" if karaoke else "?mode=original"),
                "lyrics_url": "/lyrics/" + sid}
        with LOCK:
            STATE["song"] = song; STATE["status"] = "playing"; STATE["playing"] = True
            STATE["position"] = 0.0; STATE["position_at"] = time.time()
            STATE["message"] = ""
            set_command("load", song)
    except Exception as e:
        if stale(): return
        with LOCK:
            STATE["status"] = "error"; STATE["playing"] = False; STATE["message"] = str(e)

def start_job(job):
    with LOCK:
        STATE["job_seq"] += 1
        job = dict(job); job["_seq"] = STATE["job_seq"]
    threading.Thread(target=process_song, args=(job,), daemon=True).start()

def advance_queue(expected_id=None):
    with LOCK:
        if expected_id and (not STATE["song"] or STATE["song"].get("id") != expected_id):
            return
        if STATE["status"] == "processing":
            if expected_id: return
            STATE["job_seq"] += 1  # manual Next cancels the processing job
        STATE["status"] = "processing"
        nxt = STATE["queue"].pop(0) if STATE["queue"] else None
    if nxt:
        start_job(nxt)
    else:
        with LOCK:
            STATE["status"] = "idle"; STATE["playing"] = False; STATE["song"] = None
            STATE["message"] = ""
            set_command("stop")

# ---------------- HTTP ----------------
def safe_sid(sid):
    return sid if re.fullmatch(r'[A-Za-z0-9._-]+', sid or "") and ".." not in sid else None

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin == PAGES_ORIGIN or re.fullmatch(r'http://(localhost|127\.0\.0\.1)(:\d+)?', origin or ""):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Filename")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        # Chrome Private Network Access: public (Pages) -> private (LAN) preflight.
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "86400")
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)
    def do_OPTIONS(self): self._send(204, b"")
    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return {}
        try: return json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        except Exception: return {}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html", "/controller.html"):
            # Fallback controller served by the server itself (http, same origin):
            # use this when the https Pages controller is blocked by mixed content.
            f = ROOT / "controller.html"
            return self._send(200, f.read_bytes() if f.exists() else b"controller missing", "text/html; charset=utf-8")
        if path == "/health":
            return self._send(200, {"ok": True, "service": "la-discoteca",
                                    "version": VERSION, "port": PORT,
                                    "status": STATE["status"], "deps": STATE["deps"]})
        if path == "/state":
            return self._send(200, public_state())
        if path.startswith("/lyrics/"):
            sid = safe_sid(urllib.parse.unquote(path[8:]))
            if not sid: return self._send(400, {"error": "bad id"})
            f = DATA / sid / "lyrics.json"
            if f.exists(): return self._send(200, f.read_bytes())
            return self._send(404, {"error": "no lyrics"})
        if path.startswith("/audio/"):
            sid = safe_sid(urllib.parse.unquote(path[7:]))
            if not sid: return self._send(400, {"error": "bad id"})
            mode = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("mode", ["karaoke"])[0]
            folder = DATA / sid
            f = folder / "instrumental.wav" if mode == "karaoke" else None
            if mode == "karaoke" and not f.exists():
                return self._send(404, {"error": "no audio"})
            if f is None or not f.exists():
                f = next((p for p in folder.glob("original.*")
                          if p.suffix in (".mp3", ".m4a", ".wav", ".opus", ".webm", ".ogg")), None)
            if not f or not f.exists():
                return self._send(404, {"error": "no audio"})
            return self._serve_file(f)
        return self._send(404, {"error": "not found"})

    def _serve_file(self, f):
        size = f.stat().st_size
        ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
        rng = self.headers.get("Range", "")
        m = re.match(r'bytes=(\d*)-(\d*)', rng)
        start, end, code = 0, size - 1, 200
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
            else:  # suffix range: last N bytes
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1); code = 206
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self._cors()
                self.end_headers(); return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self._cors()
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start); remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk: break
                self.wfile.write(chunk); remaining -= len(chunk)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/upload":
            name = Path(urllib.parse.unquote(self.headers.get("X-Filename", "upload.mp3"))).name
            inbox = DATA / "inbox"; inbox.mkdir(exist_ok=True)
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 200 * 1024 * 1024:
                return self._send(413, {"error": "file too large"})
            dest = inbox / name
            with open(dest, "wb") as fh:
                remaining = n
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk: break
                    fh.write(chunk); remaining -= len(chunk)
            return self._send(200, {"ok": True, "local_file": str(dest), "name": name})
        body = self._json_body()
        with LOCK:
            if path == "/play":
                job = {"url": body.get("url"), "local_file": body.get("local_file"),
                       "karaoke": body.get("karaoke", True), "title": body.get("title")}
                STATE["status"] = "processing"; STATE["message"] = "Preparing…"
                threading.Thread(target=start_job, args=(job,), daemon=True).start()
            elif path == "/queue":
                job = {"url": body.get("url"), "local_file": body.get("local_file"),
                       "karaoke": body.get("karaoke", True), "title": body.get("title")}
                STATE["queue"].append(job)
                STATE["message"] = ""
            elif path == "/pause":
                if STATE["song"]:
                    STATE["position"] = now_pos(); STATE["position_at"] = time.time()
                    STATE["playing"] = False; STATE["status"] = "paused"; set_command("pause")
            elif path == "/resume":
                if STATE["song"]:
                    STATE["position_at"] = time.time(); STATE["playing"] = True
                    STATE["status"] = "playing"; set_command("resume")
            elif path == "/seek":
                STATE["position"] = max(0.0, float(body.get("position", 0))); STATE["position_at"] = time.time()
                set_command("seek", STATE["position"])
            elif path == "/volume":
                STATE["volume"] = max(0.0, min(1.0, float(body.get("volume", 0.8))))
                set_command("volume", STATE["volume"])
            elif path == "/next":
                threading.Thread(target=advance_queue, daemon=True).start()
            elif path == "/ended":
                threading.Thread(target=advance_queue, args=(body.get("id"),), daemon=True).start()
            elif path == "/tv-report":
                STATE["tv"] = {"position": body.get("position", 0),
                                "duration": body.get("duration", 0), "seen_at": time.time()}
            else:
                return self._send(404, {"error": "not found"})
        return self._send(200, public_state())

if __name__ == "__main__":
    print("La Discoteca server on http://0.0.0.0:%d  deps=%s" % (PORT, STATE["deps"]))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
