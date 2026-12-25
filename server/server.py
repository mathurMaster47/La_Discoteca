#!/usr/bin/env python3
"""La Discoteca server — Pi 5 / Chromebook. Stdlib HTTP, optional yt-dlp/demucs/whisper."""
import json, os, re, sys, html, shlex, time, threading, subprocess, shutil, mimetypes, urllib.request, urllib.parse, urllib.error, hmac, hashlib, signal, socket, unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def _env_num(name, default, cast):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return cast(default)
    try:
        return cast(raw)
    except Exception:
        # A typo in ~/.config/la-discoteca.env used to die with a bare
        # traceback; name the variable so start.sh logs point at the fix.
        print("FATAL: %s=%r is not a number. Fix it in the env file, then restart."
              % (name, raw), flush=True)
        sys.exit(2)

ROOT = Path(__file__).resolve().parent
# An empty LA_DISCOTECA_DATA= in the env file used to mean Path("") == the
# current directory, so the cache landed wherever start.sh was run from.
_data_env = (os.environ.get("LA_DISCOTECA_DATA") or "").strip()
DATA = Path(_data_env) if _data_env else ROOT / "data"
try:
    DATA.mkdir(parents=True, exist_ok=True)
except OSError as e:
    print("FATAL: cannot create data directory %s (%s). Fix LA_DISCOTECA_DATA "
          "in the env file, then restart." % (DATA, e), flush=True)
    sys.exit(2)
def _fatal_env(name, why):
    print("FATAL: %s %s. Fix it in the env file, then restart." % (name, why),
          flush=True)
    sys.exit(2)
PORT = _env_num("PORT", "8765", int)
if not 1 <= PORT <= 65535:
    # PORT=0 binds a random ephemeral port while start.sh/Funnel wait on the
    # configured one; >65535 died later with a bare OverflowError.
    _fatal_env("PORT=%d" % PORT, "is not a usable port (1-65535)")
VERSION = "1.6.12"
STARTED_AT = time.time()
PIN = os.environ.get("LA_DISCOTECA_PIN", "").strip()
def _env_gb(name, default):
    gb = _env_num(name, default, float)
    # nan/inf crashed int() with a bare traceback; a negative cache cap
    # evicted every cached song, a negative inbox cap rejected all uploads.
    if gb != gb or abs(gb) == float("inf") or gb < 0 or gb > 1000000:
        _fatal_env("%s=%r" % (name, os.environ.get(name)),
                   "must be a number of GB between 0 and 1000000")
    return int(gb * 1024**3)
CACHE_MAX_BYTES = _env_gb("LA_DISCOTECA_CACHE_GB", "5")
QUEUE_MAX = 20
# A 3-hour compilation / a live stream must not fill the disk or hold the
# pipeline for half an hour. 0 disables the duration cap (live still refused).
MAX_DURATION_S = _env_num("LA_DISCOTECA_MAX_DURATION_S", "3600", int)
if MAX_DURATION_S < 0:
    _fatal_env("LA_DISCOTECA_MAX_DURATION_S=%d" % MAX_DURATION_S,
               "must be 0 (no cap) or a positive number of seconds")
MAX_DURATION_S = min(MAX_DURATION_S, 86400) if MAX_DURATION_S else 0
# A typo here used to fail every karaoke song with a bare ValueError from
# inside the pipeline; fall back to the default and say so at boot instead.
try:
    DEMUCS_TIMEOUT_S = int(os.environ.get("DEMUCS_TIMEOUT") or 1800)
except Exception:
    print("WARNING: DEMUCS_TIMEOUT=%r is not a number; using 1800."
          % os.environ.get("DEMUCS_TIMEOUT"), flush=True)
    DEMUCS_TIMEOUT_S = 1800
DEMUCS_TIMEOUT_S = max(60, min(86400, DEMUCS_TIMEOUT_S))
DEMUCS_MAX_S = 1200   # >20 min: play original rather than time out stripping
WHISPER_MAX_S = 900   # >15 min with no lyrics found: do not hog the lyrics lock
WHISPER_TIMEOUT_S = max(60, min(3600, _env_num("WHISPER_TIMEOUT", "900", int)))
HEADER_DEADLINE_S = 15   # absolute, trickling headers cannot reset it
BODY_DEADLINE_S = 30     # JSON bodies; uploads use per-chunk stall timeout
TV_STALE_S = 15       # no TV report for this long => freeze authoritative pos
WATCHDOG_INTERVAL_S = 5
WATCHDOG_END_GRACE_S = 15    # playing past duration+this => advance/stop
WATCHDOG_FROZEN_S = 600      # frozen (TV gone) this long => advance/stop
PIN_MAX_FAILURES = 10        # wrong-PIN attempts per client IP ...
PIN_WINDOW_S = 300           # ... within this window, then 429 until it slides
LYRICS_WAIT_S = 180          # hold playback for lyrics at most this long
# 60s expired before slow LRCLIB (up to ~48s of attempts) + translation
# (25s cap) could land, and long before Whisper. The waiter now also
# releases as soon as the lyrics builder finishes with nothing, so this
# longer cap only bites while lyrics are genuinely still being built.
# Hold for vocal stripping long enough for the low-RAM Python MDX path
# (measured ~1.6x song length, plus ffmpeg/model-load overhead), not
# just ~realtime Rust MDX: duration*2.2+60, capped. A strip that fails
# releases the hold immediately; user Resume/Next/Pause overrides.
STRIP_WAIT_MAX_S = 1200
MDX_MIN_FREE_MB = 350        # MDX may attempt with little free RAM (see below)
DEMUCS_MIN_FREE_MB = 1200    # PyTorch/Demucs needs far more headroom
# Progressive strip: MDX strips in segments; each segment publishes an
# immutable full-duration splice (stripped prefix + original tail) and
# playback starts once the stripped frontier is far enough ahead to
# stay ahead (threshold from measured strip rate), instead of waiting
# ~1x song length for the whole strip. Segment length trades start
# latency against per-segment model reload + boundary joins.
PROGRESSIVE_MIN_S = 45       # shorter songs strip whole, no segment joins
PROGRESSIVE_SEG_S = 45
PROGRESSIVE_CTX_S = 4        # context each side, trimmed after stripping
UPLOAD_MAX_BYTES = 200 * 1024 * 1024
INBOX_MAX_BYTES = _env_gb("LA_DISCOTECA_INBOX_GB", "2")
UPLOAD_DISK_RESERVE_BYTES = 200 * 1024 * 1024  # keep this much free after an upload
TITLE_MAX = 200
ARTIST_MAX = 120
def mono():
    return time.monotonic()
def log(*a):
    print("[%s]" % time.strftime("%H:%M:%S"), *a, flush=True)
# GitHub Pages UI origin allowed to call this LAN server (see README: mixed content).
PAGES_ORIGIN = "https://mathurmaster47.github.io"
# DNS-rebinding guard: a hostile domain resolving to this LAN/Funnel host
# must not become a same-origin controller. Only loopback, private/link-local
# IPs, Tailscale *.ts.net, mDNS *.local, and env-listed hosts are served.
ALLOWED_HOSTS = {h.strip().lower() for h in
                 os.environ.get("LA_DISCOTECA_ALLOWED_HOSTS", "").split(",") if h.strip()}
def _host_allowed(host_header):
    host = (host_header or "").strip().lower()
    if not host or len(host) > 255 or any(c in host for c in " /\\@"):
        return False
    if host.startswith("["):  # [::1]:8080
        name = host[1:].split("]", 1)[0]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    name = name.rstrip(".")
    if name in ALLOWED_HOSTS or name in ("localhost",):
        return True
    if name.endswith(".ts.net") or name.endswith(".local"):
        return True
    if "." not in name and re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?', name):
        return True  # single-label LAN hostname; attacker FQDNs are dotted
    try:
        import ipaddress
        ip = ipaddress.ip_address(name)
        return ip.is_loopback or ip.is_private or ip.is_link_local or ip in ipaddress.ip_network('100.64.0.0/10')
    except Exception:
        return False
LOCK = threading.RLock()  # handlers assign job seq synchronously under LOCK
JOB_LOCK = threading.Lock()  # one pipeline at a time: no parallel Demucs/Whisper OOM
LYRICS_LOCK = threading.Lock()  # lyrics jobs serialised, but never block playback
SEARCH_LOCK = threading.Lock()  # one yt-dlp search/playlist expansion at a time
STRIP_LOCK = threading.Lock()  # one background Demucs at a time
_STRIPPING = {}  # sid -> instance with a background strip queued/running
_PREFETCHING = set()
_prefetch_gen = [0]  # bumped when the prefetched queue head is removed
_qid=[0]
_CLEANUP_LOCK = threading.Lock()  # one eviction scan at a time
_STREAMS = {}  # sid -> open audio streams; eviction must skip these
_STREAMS_LOCK = threading.Lock()
SETTINGS_FILE = DATA / "settings.json"
LIBRARY_FILE = DATA / "library.json"
HISTORY_MAX = 50
FAVOURITES_MAX = 100
PLAYLIST_FETCH_MAX = 50

def _json_safe(obj):
    """Replace non-finite floats (NaN/Infinity from corrupt cache files or
    hostile input) so json.dumps(allow_nan=False) can never crash a handler
    or write invalid JSON the UI cannot parse."""
    if isinstance(obj, float):
        return obj if obj == obj and abs(obj) != float("inf") else 0.0
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj

def _dumps(obj):
    return json.dumps(_json_safe(obj), ensure_ascii=False, allow_nan=False)

def _read_json(path, default, max_bytes=5 * 1024 * 1024):
    try:
        if path.stat().st_size > max_bytes:
            return default  # a corrupt/hostile multi-GB state file must not OOM boot
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default  # corrupt/missing persisted state must never stop boot

def _write_json(path, data):
    tmp = path.with_name("%s.%d-%d-%d.tmp" % (path.name, os.getpid(),
                                              threading.get_ident(), time.time_ns()))
    try:
        tmp.write_text(_dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        log("persist failed", path.name, e)
    finally:
        tmp.unlink(missing_ok=True)

def _clamp_float(v, lo, hi, fallback):
    if isinstance(v, bool):
        return fallback  # JSON true is not volume=1 / seek to 1s / duration 1
    try:
        v = float(v)
    except Exception:
        return fallback
    if v != v or v in (float("inf"), float("-inf")):
        return fallback
    return max(lo, min(hi, v))

def _clamp_duration(v, fallback=0):
    """Every duration that reaches state/meta/UI: finite, 0..24h. A NaN or
    1e308 from a corrupt meta.json used to poison /state and the watchdog."""
    return _clamp_float(v, 0, 86400, fallback)

def _truncate(v, limit):
    if not isinstance(v, str): return ""
    # Lone surrogates (JSON "\ud800") used to 500 every /state encode.
    return v.encode("utf-8", "replace").decode("utf-8").strip()[:limit]

_SETTINGS = _read_json(SETTINGS_FILE, {})
_LIBRARY = _read_json(LIBRARY_FILE, {})
if not isinstance(_LIBRARY.get("history"), list): _LIBRARY["history"] = []
if not isinstance(_LIBRARY.get("favourites"), list): _LIBRARY["favourites"] = []

STRIP_PROVIDERS = ("auto", "mvsep", "freeai")
def _clean_strip_provider(v):
    return v if v in STRIP_PROVIDERS else "auto"

def persist_settings():
    _write_json(SETTINGS_FILE, {"volume": STATE["volume"],
                                "lyrics_offset": STATE["lyrics_offset"],
                                "strip_provider": STATE.get("strip_provider", "auto"),
                                "show_transliteration": STATE.get("show_transliteration", True)})

def _clean_entry(e):
    """Validate a history/favourite entry; anything malformed is dropped
    rather than served to the UI or replayed."""
    if not isinstance(e, dict):
        return None
    vid = e.get("id")
    if not (isinstance(vid, str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', vid)):
        vid = yt_id(e.get("url") or "") if 'yt_id' in globals() else None
    if not vid:
        return None
    title = e.get("title") if isinstance(e.get("title"), str) else ""
    artist = e.get("artist") if isinstance(e.get("artist"), str) else ""
    return {"id": vid, "url": "https://www.youtube.com/watch?v=" + vid,
            "title": _truncate(title, TITLE_MAX) or vid,
            "artist": _truncate(artist, ARTIST_MAX),
            "duration": _clamp_duration(e.get("duration")),
            "karaoke": e.get("karaoke", True) is not False,
            "played_at": _clamp_float(e.get("played_at"), 0, 4102444800, 0)}

def library_public():
    with LOCK:
        # Clean first, then collect ids: collecting from the raw list crashed
        # /library on a malformed persisted entry (non-dict / missing id).
        def cleaned(entries, cap):
            out = []
            for e in entries if isinstance(entries, list) else []:
                c = _clean_entry(e)
                if c:
                    out.append(c)
                if len(out) >= cap:
                    break
            return out
        history = cleaned(_LIBRARY.get("history"), HISTORY_MAX)
        favourites = cleaned(_LIBRARY.get("favourites"), FAVOURITES_MAX)
        fav_ids = {e["id"] for e in favourites}
        for c in history + favourites:
            c["favourite"] = c["id"] in fav_ids
        return {"history": history, "favourites": favourites}

def _save_library():
    _write_json(LIBRARY_FILE, _LIBRARY)

def record_history(song):
    entry = _clean_entry(dict(song or {}, played_at=time.time()))
    if not entry:
        return
    with LOCK:
        _LIBRARY["history"] = [e for e in _LIBRARY["history"]
                               if not (isinstance(e, dict) and e.get("id") == entry["id"])]
        _LIBRARY["history"].insert(0, entry)
        del _LIBRARY["history"][HISTORY_MAX:]
        _save_library()

STATE = {
    "status": "idle",          # idle|processing|ready|playing|paused|error
    "message": "",
    "song": None,              # {id,title,artist,duration,karaoke,audio_url,lyrics_url}
    "playing": False,
    "position": 0.0,           # seconds, authoritative target for TV
    "position_at": mono(),     # monotonic: laptop sleep must not skip the song
    "volume": _clamp_float(_SETTINGS.get("volume"), 0, 1, 0.8),
    # +offset = lyrics shown earlier (use when lyrics lag the singing).
    "lyrics_offset": _clamp_float(_SETTINGS.get("lyrics_offset"), -10, 10, 0),
    "strip_provider": _clean_strip_provider(_SETTINGS.get("strip_provider")),
    "show_transliteration": _SETTINGS.get("show_transliteration") is not False,
    "queue": [],
    # Pause-until-ready hold: status stays "paused" (existing UIs hold the
    # TV correctly) and these flags say why. Cleared individually as each
    # becomes ready / times out; playback starts when both are clear.
    "waiting_lyrics": False,
    "waiting_strip": False,
    "command_seq": 0,
    "command": None,           # {type, value, seq} latest, for old TV clients
    "commands": [],            # ring of recent commands, for newer clients
    "tv": {"position": 0, "duration": 0, "seen_at": 0},
    "job_seq": 0,
    "deps": {},
    "_tv_seen_mono": 0.0,
    "_pos_frozen": False,
    "_song_started_mono": 0.0,
    "_play_seq": 0,
    "_processing_key": None,
    "_processing_karaoke": True,
    "_wait_instance": None,
    "_lyrics_wait_deadline": 0.0,
    "_strip_wait_deadline": 0.0,
    "_wait_release_message": "",
}

def _cloud_only():
    """User 2026-12-25: no local fallback, cloud only. Default on when
    a free cloud key is configured; LA_DISCOTECA_CLOUD_ONLY=0 opts out."""
    v = os.environ.get("LA_DISCOTECA_CLOUD_ONLY", "").strip().lower()
    if v in ("1", "true", "yes"):
        return True
    if v in ("0", "false", "no"):
        return False
    return bool(os.environ.get("MVSEP_API_KEY", "").strip()
                or os.environ.get("FREEAI_API_KEY", "").strip())

def deps():
    d = {}
    d["yt_dlp"] = bool(shutil.which("yt-dlp")) or _module("yt_dlp")
    d["demucs"] = _module("demucs")
    d["faster_whisper"] = _module("faster_whisper")
    d["whisper"] = _module("whisper")
    d["ffmpeg"] = bool(shutil.which("ffmpeg"))
    d["ffprobe"] = bool(shutil.which("ffprobe"))
    d["music_ai"] = bool(os.environ.get("MUSIC_AI_API_KEY", "").strip())
    d["stemsplit"] = bool(os.environ.get("STEMSPLIT_API_KEY", "").strip())
    d["mvsep"] = bool(os.environ.get("MVSEP_API_KEY", "").strip())
    d["freeai"] = bool(os.environ.get("FREEAI_API_KEY", "").strip())
    d["groq"] = bool(os.environ.get("GROQ_API_KEY", "").strip())
    d["cloud_only"] = _cloud_only()
    d["strip_provider"] = STATE.get("strip_provider", "auto")
    return d

def _module(name):
    try:
        import importlib.util
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False

_deps_at = [0]
def deps_cached(force=False):
    if force or time.time() - _deps_at[0] > 300:
        _deps_at[0] = time.time()  # claim first: simultaneous polls must not all re-check
        STATE["deps"] = deps()
    return STATE["deps"]
STATE["deps"] = deps(); _deps_at[0] = time.time()

def _tv_stale():
    seen = STATE.get("_tv_seen_mono") or 0
    return bool(seen) and mono() - seen > TV_STALE_S

def now_pos(mutate=True):
    """Authoritative position. Caller should hold LOCK (it may re-anchor).
    If the TV stops reporting (Funnel drop / laptop sleep / TV off) the audio
    has stalled at its buffer, so freeze instead of advancing to the end and
    skipping the rest of the song on reconnect. A TV report unfreezes.
    mutate=False (HEAD) computes the same value without re-anchoring."""
    if not STATE["playing"]:
        return STATE["position"]
    if STATE.get("_pos_frozen"):
        return STATE["position"]
    elapsed = max(0.0, mono() - STATE["position_at"])
    if _tv_stale():
        seen = STATE["_tv_seen_mono"]
        allowed = (seen - STATE["position_at"] + TV_STALE_S) if seen >= STATE["position_at"] else TV_STALE_S
        frozen = STATE["position"] + max(0.0, min(elapsed, allowed))
        if not mutate:
            return frozen
        STATE["position"] = frozen
        STATE["position_at"] = mono()
        STATE["_pos_frozen"] = True
        log("TV not reporting for >%ds: position frozen at %.1fs" % (TV_STALE_S, STATE["position"]))
        return STATE["position"]
    return STATE["position"] + elapsed

def set_command(ctype, value=None):
    STATE["command_seq"] += 1
    STATE["command"] = {"type": ctype, "value": value, "seq": STATE["command_seq"]}
    # Single-slot command can be overwritten before the TV's 1s poll (e.g.
    # volume right after load). Keep a ring so newer clients can replay all.
    STATE["commands"] = (STATE.get("commands") or [])[-7:] + [STATE["command"]]

def apply_seek(pos):
    """Seek only a loaded, non-processing song; a stray seek during download
    used to hit the old song / the next song. Returns True if applied."""
    with LOCK:
        if not STATE["song"] or STATE["status"] not in ("playing", "paused"):
            return False
        dur = _clamp_duration((STATE["song"] or {}).get("duration"))
        STATE["position"] = max(0.0, min(_clamp_float(pos, 0, 86400, 0), dur or 86400))
        song = STATE["song"]
        ready_until = _clamp_duration(song.get("partial_ready_until"))
        if ready_until and song.get("id") in _STRIPPING \
                and STATE["position"] > ready_until:
            STATE["message"] = ("That part is not stripped yet — vocals "
                                "until stripping catches up.")
        STATE["position_at"] = mono()
        STATE["_pos_frozen"] = _tv_stale()
        set_command("seek", STATE["position"])
        return True

def public_state(mutate=True):
    with LOCK:
        s = dict(STATE)
        pos = now_pos(mutate=mutate)
        dur = _clamp_duration((STATE["song"] or {}).get("duration"))
        if dur: pos = min(pos, dur)
        s["position"] = round(_clamp_float(pos, 0, 86400, 0), 2)
        # Copy nested dicts too: _send JSON-encodes after LOCK is released,
        # and a concurrent job must not mutate a response mid-encode.
        if isinstance(s.get("song"), dict):
            s["song"] = dict(s["song"])
            s["song"]["title"] = _truncate(s["song"].get("title"), TITLE_MAX)
            s["song"]["artist"] = _truncate(s["song"].get("artist"), ARTIST_MAX)
            s["song"]["duration"] = dur
        if isinstance(s.get("command"), dict): s["command"] = dict(s["command"])
        if isinstance(s.get("deps"), dict): s["deps"] = dict(s["deps"])
        s["commands"] = [dict(c) if isinstance(c, dict) else c
                         for c in (STATE.get("commands") or [])]
        s["tv"] = dict(STATE.get("tv") or {})
        s["tv"]["position"] = _clamp_float(s["tv"].get("position"), 0, 86400, 0)
        s["tv"]["duration"] = _clamp_duration(s["tv"].get("duration"))
        s["queue"] = [{"qid": q.get("qid"), "url": q.get("url"),
                       "title": _truncate(q.get("title"), TITLE_MAX) or None,
                       "karaoke": q.get("karaoke", True),
                       "local": bool(q.get("local_file"))} for q in STATE["queue"]]
        for k in list(s):
            if k.startswith("_") or k in ("job_seq", "failures"):
                s.pop(k, None)
        s["waiting_lyrics"] = bool(STATE.get("waiting_lyrics"))
        s["waiting_strip"] = bool(STATE.get("waiting_strip"))
        s["waiting"] = s["waiting_lyrics"] or s["waiting_strip"]
        _waits = []
        if s["waiting_lyrics"]:
            _waits.append(max(0.0, STATE.get("_lyrics_wait_deadline", 0) - mono()))
        if s["waiting_strip"]:
            _waits.append(max(0.0, STATE.get("_strip_wait_deadline", 0) - mono()))
        # Countdown to the timeout fallback (ready sooner releases earlier).
        s["wait_timeout_remaining_s"] = round(max(_waits), 1) if _waits else 0
        s["tv_seen_age_s"] = round(mono() - STATE["_tv_seen_mono"], 1) if STATE.get("_tv_seen_mono") else None
        s["position_frozen"] = bool(STATE.get("_pos_frozen")
                                    or (not mutate and STATE["playing"] and _tv_stale()))
        return s

def _clear_wait_locked():
    """Caller holds LOCK. Cancel any pause-until-ready hold (user override,
    next/play, advance, error). Does not change status/playing itself."""
    STATE["waiting_lyrics"] = False
    STATE["waiting_strip"] = False
    STATE["_wait_instance"] = None
    STATE["_lyrics_wait_deadline"] = 0.0
    STATE["_strip_wait_deadline"] = 0.0
    STATE["_wait_release_message"] = ""

def _wait_message_locked():
    if STATE.get("waiting_lyrics") and STATE.get("waiting_strip"):
        return "Waiting for lyrics and vocal stripping…"
    if STATE.get("waiting_lyrics"):
        return "Waiting for lyrics…"
    if STATE.get("waiting_strip"):
        return "Stripping vocals… waiting to start"
    return ""

def _update_wait_locked(now=None):
    """Caller holds LOCK. Clear each wait as it becomes ready or times
    out; when both are clear, start playback. Returns True if released.
    Called by the waiter thread (0.25s) and the watchdog (5s), so a dead
    waiter can never leave a song paused forever."""
    if not (STATE.get("waiting_lyrics") or STATE.get("waiting_strip")):
        return False
    song = STATE.get("song") or {}
    if not song or song.get("instance") != STATE.get("_wait_instance"):
        _clear_wait_locked()
        return False
    now = mono() if now is None else now
    sid = song.get("id")
    lyrics_timed_out = strip_timed_out = False
    if STATE.get("waiting_lyrics"):
        lyrics_ready = valid_lyrics_file(DATA / sid / "lyrics.json",
                                          allow_none=True)
        lyrics_timed_out = (not lyrics_ready
                            and now >= STATE.get("_lyrics_wait_deadline", 0)
                            and sid in _lyrics_inflight)
        if lyrics_ready or now >= STATE.get("_lyrics_wait_deadline", 0) \
                or sid not in _lyrics_inflight:
            # Builder finished with no file (transient Whisper deferral,
            # relevance drop, error): waiting out the full deadline
            # could never produce lyrics, it just paused the song.
            # _queue_lyrics reserves _lyrics_inflight synchronously, so
            # "not inflight" cannot mean "thread not started yet".
            STATE["waiting_lyrics"] = False
    if STATE.get("waiting_strip"):
        # Progressive strip: a partial instrumental covering well past
        # the held position is enough to start; the rest strips ahead
        # of playback and swaps in. Full-strip completion (sid leaving
        # _STRIPPING) also releases, as before.
        # Published prog (full-duration splice) already loaded by
        # _publish_partial: strip hold is satisfied.
        partial_ready = bool(_clamp_duration(song.get("partial_until"))) \
            and "mode=prog" in (song.get("audio_url") or "")
        strip_timed_out = (now >= STATE.get("_strip_wait_deadline", 0)
                           and sid in _STRIPPING and not partial_ready)
        if partial_ready or now >= STATE.get("_strip_wait_deadline", 0) \
                or sid not in _STRIPPING:
            # Strip thread removes _STRIPPING only after swapping to
            # karaoke (success) or setting the failure message, so
            # releasing here never starts the original a beat before
            # the swap.
            STATE["waiting_strip"] = False
    if STATE.get("waiting_lyrics") or STATE.get("waiting_strip"):
        if "%" not in (STATE.get("message") or ""):
            STATE["message"] = _wait_message_locked()
        return False
    was_strip_wait = bool(STATE.get("_strip_wait_deadline"))
    release_message = STATE.get("_wait_release_message") or ""
    _clear_wait_locked()
    if STATE["status"] == "paused" and STATE.get("song"):
        STATE["status"] = "playing"; STATE["playing"] = True
        STATE["position_at"] = now
        STATE["_pos_frozen"] = _tv_stale()
        STATE["_song_started_mono"] = now
        if strip_timed_out or lyrics_timed_out:
            # Timeout fallback must not look like success: the old code
            # left a stale "Stripping vocals… 42% (waiting to start)"
            # message up while the original played, or silently cleared
            # "Waiting for lyrics…". Strip/lyrics keep running in the
            # background and swap/arrive when ready.
            notes = []
            if strip_timed_out:
                notes.append("Vocals not stripped yet — playing original "
                             "for now; will swap when ready.")
            if lyrics_timed_out:
                notes.append("Lyrics not ready yet — playing without "
                             "them for now.")
            existing = STATE.get("message") or ""
            if existing and not existing.startswith(
                    ("Waiting", "Stripping vocals")):
                notes.insert(0, existing)  # e.g. strip-failure note
            STATE["message"] = " ".join(notes)
        elif (STATE.get("message") or "").startswith(
                ("Waiting", "Stripping vocals")):
            STATE["message"] = release_message
        # Instrumental landed during the hold but no swap-load was sent
        # for this instance (replay while a previous strip was running):
        # TV buffered the original fallback, so reload karaoke explicitly.
        loaded_until = _clamp_duration(song.get("partial_until"))
        ready_until = _clamp_duration(song.get("partial_ready_until"))
        ready_seg = song.get("partial_ready_seg")
        if was_strip_wait and _instrumental_current(DATA / sid) \
                and "mode=karaoke&" not in (song.get("audio_url") or ""):
            song = dict(song); song["karaoke"] = True
            song.pop("partial_until", None); song.pop("partial_ready_until", None)
            song["audio_url"] = "/audio/" + sid + "?mode=karaoke&v=%d-final" % song["instance"]
            song["start_pos"] = round(STATE["position"], 2)
            STATE["song"] = song
            set_command("load", song)
        elif was_strip_wait and isinstance(ready_seg, int) \
                and ready_until > loaded_until \
                and ready_until >= _clamp_duration(song.get("strip_threshold")):
            # Partial landed during the hold but publish did not load it
            # (e.g. lyrics were the last hold to clear): load it now
            # instead of resuming the original/ended partial.
            song = dict(song); song["karaoke"] = True
            song["partial_until"] = ready_until
            song["partial_seg"] = ready_seg
            song["audio_url"] = ("/audio/" + sid
                                 + "?mode=prog&seg=%d&v=%d"
                                 % (ready_seg, song["instance"]))
            song["start_pos"] = round(STATE["position"], 2)
            STATE["song"] = song
            set_command("load", song)
        else:
            set_command("resume")
        log("lyrics/strip ready (or timed out): starting", sid)
        return True
    return False

def _waiter_thread(instance):
    while True:
        time.sleep(0.25)
        with LOCK:
            if STATE.get("_wait_instance") != instance or not (
                    STATE.get("waiting_lyrics") or STATE.get("waiting_strip")):
                return
            if _update_wait_locked():
                return

# ---------------- transliteration (pure python Devanagari -> Roman) ----------------
_VOWELS = {'अ':'a','आ':'aa','इ':'i','ई':'ee','उ':'u','ऊ':'oo','ऋ':'ri','ए':'e','ऐ':'ai','ओ':'o','औ':'au','ऑ':'o','ॐ':'om'}
# Vowel signs only. Anusvara/chandrabindu/visarga (_SIGNS) are NOT vowel
# signs: संगीत is sangeet, not sngeet -- the consonant keeps its vowel.
_MATRAS = {'ा':'aa','ि':'i','ी':'ee','ु':'u','ू':'oo','ृ':'ri','े':'e','ै':'ai','ो':'o','ौ':'au','ॉ':'o'}
_SIGNS = {'ं':'n','ँ':'n','ः':'h'}
_CONS = {'क':'k','ख':'kh','ग':'g','घ':'gh','ङ':'ng','च':'ch','छ':'chh','ज':'j','झ':'jh','ञ':'ny',
'ट':'t','ठ':'th','ड':'d','ढ':'dh','ण':'n','त':'t','थ':'th','द':'d','ध':'dh','न':'n','प':'p','फ':'ph','ब':'b','भ':'bh','म':'m',
'य':'y','र':'r','ल':'l','व':'v','श':'sh','ष':'sh','स':'s','ह':'h','ळ':'l'}
# Nukta forms arrive as base + U+093C (or precomposed); the old table keyed
# them as two-codepoint strings the per-char loop could never match, so
# फ़िल्म came out as pha़ilm. Map base -> nukta form instead.
_NUKTA = {'ड':'r','ढ':'rh','क':'q','ख':'kh','ग':'g','ज':'z','फ':'f'}
_DIGITS = {'०':'0','१':'1','२':'2','३':'3','४':'4','५':'5','६':'6','७':'7','८':'8','९':'9'}

def _transliterate_devanagari(text):
    if not text or not re.search(r'[\u0900-\u097F]', text):
        return ""
    try:
        from indic_transliteration import sanscript
        from indic_transliteration.sanscript import transliterate as _t
        return _t(text, sanscript.DEVANAGARI, sanscript.ITRANS).lower()
    except Exception:
        pass
    # NFD splits precomposed nukta letters; drop ZWJ/ZWNJ and dandas.
    text = unicodedata.normalize("NFD", text).replace("‌", "").replace("‍", "")
    # Tokens [text, kind]: kind vowel|schwa|cons|break, for schwa deletion.
    out, i, chars = [], 0, list(text)
    def tok(text_, kind="break"):
        out.append([text_, kind])
    def peek(j):
        return chars[j] if j < len(chars) else ''
    def sign_text(j):
        # Anusvara assimilates: संबंध sambandh, कंप्यूटर kampyootar.
        # (peek() may be '' and '' in 'पफबभम' is True: word-final ं is n.)
        if chars[j] == 'ं' and peek(j + 1) and peek(j + 1) in 'पफबभम':
            return 'm'
        return _SIGNS[chars[j]]
    while i < len(chars):
        c = chars[i]
        if c in _DIGITS:
            tok(_DIGITS[c]); i += 1; continue
        if c in ("।", "॥"):
            tok("."); i += 1; continue
        if c in _VOWELS:
            tok(_VOWELS[c], "vowel"); i += 1
            if peek(i) in _SIGNS:
                out[-1][0] += sign_text(i); i += 1
            continue
        if c in _CONS:
            base, i = _CONS[c], i + 1
            if peek(i) == '़':        # nukta
                base = _NUKTA.get(c, base); i += 1
            if peek(i) == '्':        # halant: no inherent a
                # ज्ञ is pronounced gy (ज्ञानी = gyaanee), स्व/द्व keep v.
                if c == 'ज' and peek(i + 1) == 'ञ':
                    i += 2
                    if peek(i) in _MATRAS:
                        tok('gy' + _MATRAS[peek(i)], "vowel"); i += 1
                    else:
                        tok('gy', "cons"); tok('a', "schwa")
                else:
                    tok(base, "cons"); i += 1
                continue
            if peek(i) in _MATRAS:
                tok(base + _MATRAS[peek(i)], "vowel"); i += 1
            elif peek(i) in _SIGNS:
                # Nasalised schwa never deletes (संगीत sangeet).
                tok(base + 'a' + sign_text(i), "vowel"); i += 1
                continue
            elif peek(i) not in _CONS and peek(i) not in _VOWELS:
                tok(base, "cons")     # word end / punctuation/danda
            else:
                tok(base, "cons"); tok('a', "schwa")
            if peek(i) in _SIGNS:
                out[-1][0] += sign_text(i); i += 1
                if out[-1][1] == "schwa":
                    out[-1][1] = "vowel"
            continue
        if c in _MATRAS:
            tok(_MATRAS[c], "vowel"); i += 1; continue
        if c in _SIGNS:
            tok(sign_text(i), "vowel"); i += 1; continue
        if c == '्':
            i += 1; continue
        tok(c); i += 1
    # Medial schwa deletion, right to left: लड़का larkaa, कितना kitnaa,
    # धड़कन dharkan -- but नमक namak and कनक kanak keep theirs, because the
    # following syllable has no surviving vowel.
    deleted = [False] * len(out)
    for idx in range(len(out) - 1, -1, -1):
        if out[idx][1] != "schwa":
            continue
        prev_vowel = False
        for j in range(idx - 1, -1, -1):
            if out[j][1] == "break":
                break
            if out[j][1] in ("vowel", "schwa"):
                # After a closed syllable the schwa stays: ज़िंदगी zindagee.
                prev_vowel = not (out[j][1] == "vowel" and out[j][0].endswith(("n", "m")))
                break
        if not prev_vowel:
            continue
        # Delete only before a single-consonant syllable with a surviving
        # vowel; before a cluster (मोहब्बत mohabbat) the schwa stays.
        j = idx + 1
        if j < len(out) and out[j][1] == "vowel":
            deleted[idx] = True       # next syllable is cons+matra (kaa, mee)
        elif j < len(out) and out[j][1] == "cons":
            j += 1
            if j < len(out) and (out[j][1] == "vowel"
                                 or (out[j][1] == "schwa" and not deleted[j])):
                deleted[idx] = True
    return ''.join(text_ for (text_, _), d in zip(out, deleted) if not d)

# ---- all-script transliteration (pronunciation line) ----
# Indic scripts (Bengali/Gurmukhi/Gujarati/Oriya/Tamil/Telugu/Kannada/
# Malayalam) share Devanagari's codepoint layout, so offset-mapping them
# onto Devanagari reuses the schwa-deletion engine above. Arabic-script
# (Urdu/Persian/Arabic), Cyrillic, Greek, Hebrew, Armenian, Georgian and
# Hangul get direct tables. Latin-only lines return "" (no duplicate line).
_INDIC_BASES = (0x0900, 0x0980, 0x0A00, 0x0A80, 0x0B00, 0x0B80, 0x0C00,
                0x0C80, 0x0D00)
def _indic_to_devanagari(text):
    out, chars, i = [], list(text), 0
    while i < len(chars):
        c = chars[i]; cp = ord(c)
        if cp == 0x0A71:  # Gurmukhi addak: geminate the next consonant
            nxt = chars[i + 1] if i + 1 < len(chars) else ""
            if nxt and 0x0A00 <= ord(nxt) < 0x0A80:
                out.append(chr(0x0900 + ord(nxt) - 0x0A00) + "्")
            i += 1; continue
        if cp == 0x0A70:  # Gurmukhi tippi = anusvara
            out.append("ं"); i += 1; continue
        if cp in (0x0A01, 0x0A02):  # adak bindi / bindi
            out.append("ं"); i += 1; continue
        if cp == 0x0A74:  # ik onkar
            out.append("ॐ"); i += 1; continue
        if 0x0D7A <= cp <= 0x0D7F:  # Malayalam chillu letters
            out.append({"ൺ": "ण्", "ൻ": "न्", "ർ": "र्", "ൽ": "ल्",
                        "ൾ": "ळ्", "ൿ": "क्"}.get(c, "")); i += 1; continue
        base = next((b for b in _INDIC_BASES if b <= cp < b + 0x80), None)
        if base is not None:
            out.append(chr(0x0900 + cp - base))
        else:
            out.append(c)
        i += 1
    return "".join(out)

_URDU_WORDS = {"محبت": "mohabbat", "دل": "dil", "پیار": "pyaar",
 "زندگی": "zindagi", "ہے": "hai", "میں": "mein", "نہیں": "nahin",
 "کیا": "kya", "بھی": "bhi", "اور": "aur", "سے": "se", "کو": "ko",
 "کا": "ka", "کی": "ki", "کے": "ke", "نے": "ne", "پر": "par",
 "یہ": "yeh", "وہ": "woh", "تیرا": "tera", "میرا": "mera",
 "تیرے": "tere", "میرے": "mere", "ہم": "hum", "تم": "tum",
 "آپ": "aap", "رات": "raat", "دن": "din", "چاند": "chaand",
 "خواب": "khwaab", "یاد": "yaad", "درد": "dard", "عشق": "ishq",
 "جنون": "junoon", "سکون": "sukoon", "خدا": "khuda", "دعا": "dua",
 "وفا": "wafa", "جان": "jaan", "کتاب": "kitaab", "سلام": "salaam",
 "تو": "to", "نہ": "na", "رب": "rab", "صنم": "sanam"}
_ARABIC = {"ا": "aa", "آ": "aa", "ب": "b", "پ": "p", "ت": "t", "ٹ": "t",
 "ث": "s", "ج": "j", "چ": "ch", "ح": "h", "خ": "kh", "د": "d", "ڈ": "d",
 "ذ": "z", "ر": "r", "ڑ": "r", "ز": "z", "ژ": "zh", "س": "s", "ش": "sh",
 "ص": "s", "ض": "z", "ط": "t", "ظ": "z", "ع": "", "غ": "gh", "ف": "f",
 "ق": "q", "ک": "k", "گ": "g", "ل": "l", "م": "m", "ن": "n", "ں": "n",
 "و": "o", "ہ": "h", "ھ": "h", "ء": "", "ی": "ee", "ے": "e",
 "ؤ": "o", "ئ": "ee", "ة": "a", "ى": "a", "ە": "e", "ڧ": "f",
 "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4", "٥": "5", "٦": "6",
 "٧": "7", "٨": "8", "٩": "9", "۰": "0", "۱": "1", "۲": "2", "۳": "3",
 "۴": "4", "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9"}
_ARABIC_VOWELS = {"َ": "a", "ِ": "i", "ُ": "u", "ٰ": "aa", "ٖ": "ee"}
def _transliterate_arabic(text):
    out = []
    for word in re.split(r"(\s+)", text):
        if not word.strip():
            out.append(word); continue
        core = word.strip("،۔؟!.,")
        if core in _URDU_WORDS:
            out.append(word.replace(core, _URDU_WORDS[core])); continue
        toks, prev_cons = [], False
        for idx, c in enumerate(word):
            if c in _ARABIC_VOWELS:
                toks.append(_ARABIC_VOWELS[c]); prev_cons = False; continue
            if c in ("ْ", "ٓ", "ٔ", "ٕ", "ـ"):
                continue
            if c == "ّ":  # shadda: geminate previous consonant
                if toks:
                    toks.append(toks[-1])
                continue
            if c not in _ARABIC:
                toks.append(c); prev_cons = False; continue
            v = _ARABIC[c]
            is_vowel = c in "اآویےؤئىة"
            if c == "ا" and idx == 0:
                v = "a"
            if c == "ہ" and idx == len(word) - 1 and idx > 0:
                v = "a"; is_vowel = True
            if prev_cons and not is_vowel and v:
                toks.append("a")  # unwritten short vowel (approx.)
            toks.append(v)
            prev_cons = bool(v) and not is_vowel
        out.append("".join(toks))
    return "".join(out)

_SIMPLE_SCRIPTS = [
 # Cyrillic (Russian/Ukrainian/Bulgarian/Serbian)
 dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяєіїґђѓєѕјљњћќџ",
          "a b v g d e yo zh z i j k l m n o p r s t u f kh ts ch sh shch '' y ' e yu ya ye yi i g dj gj ye dz j lj nj ch kj dzh".split())),
 # Greek
 dict(zip("αβγδεζηθικλμνξοπρστυφχψω",
          "a b g d e z i th i k l m n x o p r s t y f ch ps o".split())),
 # Hebrew
 dict(zip("אבגדהוזחטיךכלםמןנסעףפץצקרשת",
          "' b g d h v z kh t y kh k l m m n n s ' f f ts ts q r sh t".split())),
 # Armenian
 dict(zip("աբգդեզէըթժիլխծկհձղճմյնշոչպջռսվտրցւփքօֆ",
          "a b g d e z e y t zh i l kh ts k h dz gh ch m y n sh o ch p j r s v t r ts w p k o f".split())),
 # Georgian
 dict(zip("აბგდევზთიკლმნოპჟრსტუფქღყშჩცძწჭხჯჰ",
          "a b g d e v z t i k l m n o p zh r s t u p k gh q sh ch ts dz ts ch kh j h".split())),
]
def _transliterate_simple(text):
    text = "".join(c for c in unicodedata.normalize("NFD", text)
                   if not unicodedata.combining(c))
    out = []
    for c in text:
        low = c.lower()
        v = next((t[low] for t in _SIMPLE_SCRIPTS if low in t), None)
        out.append(v if v is not None else c)
    return "".join(out)

_HANGUL_I = "g kk n d tt r m b pp s ss '' j jj ch k t p h".split()
_HANGUL_M = "a ae ya yae eo e yeo ye o wa wae oe yo u wo we wi yu eu ui i".split()
_HANGUL_F = ["", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "l",
             "l", "l", "p", "l", "m", "p", "p", "t", "t", "ng", "t", "t",
             "k", "t", "p", "t"]
def _transliterate_hangul(text):
    out = []
    for c in text:
        cp = ord(c)
        if 0xAC00 <= cp <= 0xD7A3:
            n = cp - 0xAC00
            out.append(_HANGUL_I[n // 588] + _HANGUL_M[(n % 588) // 28]
                       + _HANGUL_F[n % 28])
        else:
            out.append(c)
    return "".join(out)

def _script_of(c):
    cp = ord(c)
    if any(b <= cp < b + 0x80 for b in _INDIC_BASES):
        return "indic"
    if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F \
            or 0x08A0 <= cp <= 0x08FF or 0xFB50 <= cp <= 0xFDFF \
            or 0xFE70 <= cp <= 0xFEFF:
        return "arabic"
    if 0xAC00 <= cp <= 0xD7A3:
        return "hangul"
    if 0x0370 <= cp <= 0x03FF or 0x0400 <= cp <= 0x04FF \
            or 0x0530 <= cp <= 0x058F or 0x0590 <= cp <= 0x05FF \
            or 0x10A0 <= cp <= 0x10FF:
        return "simple"
    return None

def transliterate(text):
    """Pronunciation line for any script we can romanise; "" for
    Latin-only lines (the original already is the pronunciation)."""
    if not text or not re.search(r"[^\x00-\x7F]", text):
        return ""
    runs, cur, kind = [], "", None
    for c in text:
        k = _script_of(c)
        if k is None and kind is not None and not c.isspace() \
                and ord(c) < 0x250:
            k = kind  # punctuation/digits inside a run stay with it
        if k != kind:
            if cur:
                runs.append((kind, cur))
            cur, kind = c, k
        else:
            cur += c
    if cur:
        runs.append((kind, cur))
    out, converted = [], False
    for k, run in runs:
        if k == "indic":
            out.append(_transliterate_devanagari(_indic_to_devanagari(run)))
            converted = True
        elif k == "arabic":
            out.append(_transliterate_arabic(run)); converted = True
        elif k == "hangul":
            out.append(_transliterate_hangul(run)); converted = True
        elif k == "simple":
            out.append(_transliterate_simple(run)); converted = True
        else:
            out.append(run)
    if not converted:
        return ""
    result = re.sub(r"\s+", " ", "".join(out)).strip()
    result = result.replace("oee", "oi").replace("aee", "ai")
    return "" if result.lower() == text.strip().lower() else result

# ---------------- translation (pluggable, no key) ----------------
def translate_lines(lines, target="en", cancel_check=None):
    """Default: MyMemory free endpoint. Override with TRANSLATE_URL env
    (GET ?q=..&langpair=xx|en returning {responseData:{translatedText}}).
    Returns list same length; empty strings on failure. TODO: swap provider here."""
    if os.environ.get("LA_DISCOTECA_NO_TRANSLATE"):
        return [""] * len(lines)
    base = os.environ.get("TRANSLATE_URL") or "https://api.mymemory.translated.net/get"
    out = []
    deadline = time.time() + 25  # never let translation stall a song
    for line in lines[:80]:  # cap free-tier usage
        if cancel_check and cancel_check():
            out.append(""); continue
        if time.time() > deadline:
            out.append(""); continue
        if not line.strip() or not re.search(r'[^\x00-\x7F]', line):
            out.append(""); continue
        try:
            # MyMemory caps q at ~500 BYTES: 450 Devanagari chars is ~1350
            # bytes and silently failed. Truncate by bytes, name Hindi.
            qtext = line.encode("utf-8")[:450].decode("utf-8", "ignore")
            src = ("hi" if re.search(r'[\u0900-\u097F]', line) else
                   "pa" if re.search(r'[\u0A00-\u0A7F]', line) else
                   "ur" if re.search(r'[\u0600-\u06FF]', line) else
                   "bn" if re.search(r'[\u0980-\u09FF]', line) else
                   "ta" if re.search(r'[\u0B80-\u0BFF]', line) else
                   "te" if re.search(r'[\u0C00-\u0C7F]', line) else
                   "autodetect")
            q = urllib.parse.urlencode({"q": qtext, "langpair": src + "|" + target})
            with urllib.request.urlopen(base + "?" + q, timeout=max(1, min(8, deadline - time.time()))) as r:
                data = json.loads(r.read(65536).decode("utf-8", "replace"))
            txt = (data.get("responseData") or {}).get("translatedText", "")
            if not isinstance(txt, str): txt = ""
            txt = txt[:500]
            out.append("" if "MYMEMORY WARNING" in txt.upper() else txt)
        except Exception:
            out.append("")
    out += [""] * (len(lines) - len(out))
    return out

# ---------------- lyrics ----------------
def parse_lrc(lrc):
    lines = []
    _off = re.search(r'\[offset:\s*([+-]?\d+)\]', lrc or '', re.I)
    offset = int(_off.group(1))/1000.0 if _off else 0.0
    for raw in (lrc or "").splitlines():
        raw = raw.strip()
        # One line may carry several timestamps (repeated chorus):
        # [00:01.00][00:05.00]text -- old parser kept "[00:05.00]text" as text.
        # Leading stamps only: a timestamp inside the lyric text itself
        # ("meet at [12:30:45]") must not spawn a duplicate line hours away.
        lead = re.match(r'^(\[(?:\d+:)?\d+:\d+(?:[.,]\d+)?\]\s*)+', raw)
        if not lead:
            continue
        stamps = re.findall(r'\[(?:(\d+):)?(\d+):(\d+(?:[.,]\d+)?)\]', lead.group(0))
        text = re.sub(r'<[^>]+>', '', raw[lead.end():]).strip()
        # [mm:ss.xx] vs [hh:mm:ss.xx]: first group present means hours.
        for h, m, sec in stamps:
            if len(h) > 6 or len(m) > 6 or len(sec) > 12:
                continue  # absurd digit counts: skip, never int()-crash
            t = _clamp_float((int(h) * 3600 if h else 0) + int(m) * 60 + float(sec.replace(',', '.')) + offset,
                             0, 86400, 0)
            if text:
                lines.append({"time": t, "text": text[:500]})
    return sorted(lines, key=lambda l: l["time"])[:1000]

_PACKAGING_SEG = re.compile(
    r'(?i)\b(official|lyrics?|video|audio|hd|4k|visualiser|visualizer|mv|'
    r'full song|karaoke|instrumental|backing track|on screen|trending|'
    r'new .{0,30}song|.{0,30}song 20\d\d|dance song|bollywood|'
    r'(hindi|punjabi|tamil|telugu|bengali|marathi|gujarati|kannada|'
    r'malayalam|urdu) song)\b')
def clean_title(title):
    """YouTube titles defeat LRCLIB: 'Jhumka Patola 💃🔥 | New Bollywood
    Dance Song | Trending Hindi Song 2026' searched with the channel
    name returned nothing, while 'Jhumka Patola' alone hits. Strip
    emoji, hashtags and packaging segments; display unchanged."""
    t = title or ''
    t = re.sub(r'#\S+', ' ', t)
    t = ''.join(c for c in t
                if unicodedata.category(c) not in ('So', 'Sk', 'Cs'))
    t = re.sub(r'[\(\[][^\)\]]*(official|lyrics?|video|audio|hd|4k|visualiser|visualizer|mv|full song|karaoke|instrumental|backing track|on screen)[^\)\]]*[\)\]]',
               '', t, flags=re.I)
    segs = [s.strip(' -') for s in t.split('|') if s.strip(' -')]
    keep = [s for s in segs if not _PACKAGING_SEG.search(s)]
    t = (keep or segs or [t])[0]
    t = re.sub(r'\b(with|w/)\s+lyrics?\b.*$', '', t, flags=re.I)
    t = re.sub(r'\b(karaoke|instrumental)\s+(version|track)?\b.*$', '', t, flags=re.I)
    t = re.sub(r'\s+', ' ', t).strip(' -')
    return t or re.sub(r'\s+', ' ', title or '').strip()

def clean_artist(artist):
    return re.sub(r'\s*-\s*Topic$', '', artist or '').strip()

_ALREADY_INSTRUMENTAL = re.compile(
    r'(?i)(\b(karaok[eé]|instrumental|backing[-\s]?track|'
    r'minus[-\s]?(one|track)|off[-\s]?vocal|no[-\s]?vocals?|'
    r'without[-\s]+vocals?|vocals?[-\s]+(removed|stripped)|'
    r'sing[-\s]?along[-\s]+track)\b|[\(\[]\s*inst\.?\s*[\)\]])')
def already_instrumental(title, artist=""):
    """Title (or karaoke-channel artist) says the upload is already a
    karaoke/instrumental/backing track: stripping it again wastes a
    minute and a cloud separation, and can only make it worse. Play
    it as-is; lyrics are still fetched (clean_title strips the
    karaoke packaging for the LRCLIB search)."""
    return bool(_ALREADY_INSTRUMENTAL.search(title or "")
                or _ALREADY_INSTRUMENTAL.search(artist or ""))

def _is_packaging_artist(artist):
    """Channel names that are not the singer: 'Barsati Studio' as artist
    poisoned the LRCLIB query for a Himesh Reshammiya song."""
    return bool(re.search(
        r'(?i)\b(studio|records|music|official|topic|karaoke|lyrics|'
        r'entertainment|productions?|channel|vevo|t-?series|zeemusic|'
        r'saregama|shemaroo|tips|yrf|eros|sony|warner|universal)\b',
        artist or ''))

def pick_lrclib(results, title="", artist="", duration=0):
    """Search fallback used to take the first synced hit even if it was a
    different-length live/remix version, so every line was mistimed."""
    cands = [r for r in (results or []) if isinstance(r, dict)
             and (isinstance(r.get("syncedLyrics"), str) and r["syncedLyrics"].strip()
                  or isinstance(r.get("plainLyrics"), str) and r["plainLyrics"].strip())]
    if not cands:
        return None
    duration = _clamp_duration(duration)
    def _tokens(x): return set(re.findall(r'[^\W_]+', (x or '').lower()))
    # Title match is what counts; the channel ("Barsati Studio") is not
    # the artist and must not dilute the overlap for the real singer.
    want_t, want_a = _tokens(title), _tokens(artist)
    def overlap(r):
        got_t = _tokens(r.get("trackName"))
        return len(want_t & got_t) / max(1, len(want_t)) if want_t else 0
    def score(r):
        rd = _clamp_duration(r.get("duration"))
        diff = abs(rd - duration) if duration and rd else 9999
        artist_hit = bool(want_a & _tokens(r.get("artistName")))
        return (0 if overlap(r) >= 0.5 else 1,
                0 if artist_hit else 1,
                0 if r.get("syncedLyrics") else 1, diff)
    cands.sort(key=score)
    best = cands[0]
    if want_t and overlap(best) < 0.5:
        return None  # search noise: a different song's lyrics are worse
    # A synced version minutes longer/shorter is worse than plain lyrics
    # (Jhumka Patola: 286s LRCLIB vs 190s upload, timings ~15s out) --
    # but plain lyrics for a different song are worse still, so only
    # fall back to a plain candidate that matches the title as well.
    if duration and best.get("syncedLyrics") and _clamp_duration(best.get("duration")) \
            and abs(_clamp_duration(best.get("duration")) - duration) > 60:
        plain = [r for r in cands if r.get("plainLyrics")
                 and (not want_t or overlap(r) >= 0.5)]
        if plain:
            # Same record usually carries both; builder prefers synced,
            # so strip it or the mistimed synced lines win anyway.
            out = dict(plain[0]); out["syncedLyrics"] = ""
            return out
    return best

def _fetch_lrclib_variants(title, artist="", duration=0, cancel_check=None):
    headers = {"User-Agent": "LaDiscoteca/1.0 (personal karaoke)"}
    def get(url):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as r:
            # Cap the read: a broken/hostile endpoint must not OOM the server.
            return json.loads(r.read(2 * 1024 * 1024).decode("utf-8", "replace"))
    raw_title = _truncate(title, TITLE_MAX)
    title, artist = clean_title(raw_title), clean_artist(_truncate(artist, ARTIST_MAX))
    duration = _clamp_duration(duration)
    # "Gulabi Aankhen | Sanam": the second segment is the distinguishing
    # cover artist, not packaging. clean_title keeps only the song, so
    # add segment pairs or the Sanam version matches the original.
    _segs = [clean_title(seg) for seg in raw_title.split('|')]
    _segs = [seg for seg in _segs if seg and not _PACKAGING_SEG.search(seg)][:3]
    # Karaoke uploads flip title order both ways: "Ed Sheeran - Sapphire"
    # and "Sapphire - Ed Sheeran", channel is packaging either way.
    # Guessing one order missed lyrics; try both, synced wins.
    pairs = [(title, artist)]
    if " - " in title:
        pre, post = title.split(" - ", 1)
        packaging = not artist or _is_packaging_artist(artist)
        if packaging:
            pairs = [(post.strip(), pre.strip()), (pre.strip(), post.strip())]
        elif artist.lower() in pre.lower():
            pairs = [(post.strip(), artist)]
        elif artist.lower() in post.lower():
            pairs = [(pre.strip(), artist)]
    # Channel-as-artist variants poison the query; always also try the
    # clean title alone (Jhumka Patola: only the title-only search hits).
    for _i, _t in enumerate(_segs):
        for _j, _a in enumerate(_segs):
            if _i != _j and (_t, _a) not in pairs:
                pairs.append((_t, _a))
    for t, a in list(pairs):
        if a and (t, "") not in pairs:
            pairs.append((t, ""))
    exact_plain = None
    for t, a in pairs:
        if not a:
            continue  # /api/get needs an artist; title-only uses search
        if cancel_check and cancel_check():
            return exact_plain  # skipped: do not hold LYRICS_LOCK for minutes
        try:
            q = urllib.parse.urlencode({"track_name": t, "artist_name": a,
                                        **({"duration": int(duration)} if duration else {})})
            data = get("https://lrclib.net/api/get?" + q)
            if isinstance(data, dict) and isinstance(data.get("syncedLyrics"), str) \
                    and data["syncedLyrics"].strip():
                # Exact hit but a very different length is a different
                # edit: synced timings would be wrong, prefer plain.
                rd = _clamp_duration(data.get("duration"))
                if not (duration and rd and abs(rd - duration) > 60):
                    return data
            if exact_plain is None and isinstance(data, dict) and isinstance(
                    data.get("plainLyrics"), str) and data["plainLyrics"].strip():
                exact_plain = dict(data)
                rd = _clamp_duration(data.get("duration"))
                if duration and rd and abs(rd - duration) > 60:
                    exact_plain["syncedLyrics"] = "" 
        except Exception:
            pass
    seen_q = set()
    for t, a in pairs:
        for params in ({"q": (a + " " + t).strip()}, {"q": t},
                       {"track_name": t}):
            key = tuple(sorted(params.items()))
            if key in seen_q or not list(params.values())[0]:
                continue
            seen_q.add(key)
            if cancel_check and cancel_check():
                return exact_plain
            try:
                q = urllib.parse.urlencode(params)
                hit = pick_lrclib(get("https://lrclib.net/api/search?" + q),
                                  t, a, duration)
                if hit and hit.get("syncedLyrics"):
                    rd = _clamp_duration(hit.get("duration"))
                    if not (duration and rd and abs(rd - duration) > 60):
                        return hit
                    exact_plain = exact_plain or hit
                else:
                    exact_plain = exact_plain or hit
            except Exception:
                pass
    return exact_plain

_groq_title_cache = {}
def groq_clean_title(title, artist=""):
    """Groq AI title cleaning: deterministic stripping cannot know that
    'Barsati Studio' is a channel, not the singer, or which segment of a
    packaged YouTube title is the song. Ask a small Groq model to extract
    {title, artist, language}; used only when deterministic LRCLIB
    variants miss, so it costs nothing on songs that already match.
    Key only from GROQ_API_KEY env, never logged. Returns dict or None."""
    key = _groq_key()
    if not key or not (title or "").strip():
        return None
    cache_key = (title, artist)
    if cache_key in _groq_title_cache:
        return _groq_title_cache[cache_key]
    result = None
    try:
        model = (os.environ.get("GROQ_CHAT_MODEL", "").strip()
                 or "openai/gpt-oss-20b")
        base = {
            "model": model, "temperature": 0, "max_tokens": 1500,
            "messages": [
                {"role": "system", "content":
                 "Extract the real song title and original artist from a "
                 "YouTube video title and channel name. Remove packaging: "
                 "emoji, hashtags, years, 'official video', 'lyrics', "
                 "'trending', 'new song', genre/language labels, and "
                 "channel/studio names that are not the singer. A named "
                 "cover/remix/version performer is distinguishing and "
                 "must be kept as artist (e.g. 'Gulabi Aankhen - Sanam' "
                 "-> title 'Gulabi Aankhen', artist 'Sanam', not the "
                 "original singer). Never strip a named author or "
                 "performer. If the artist is not stated or you are "
                 "unsure, use empty string. Do not invent a different "
                 "song. Reply JSON "
                 "only: {\"title\": str, \"artist\": str, "
                 "\"language\": ISO 639-1 code or empty}"},
                {"role": "user", "content":
                 "YouTube title: %s\nChannel: %s"
                 % (_truncate(title, TITLE_MAX),
                    _truncate(artist, ARTIST_MAX))},
            ]}
        content = None
        # JSON mode on the reasoning model intermittently 400s
        # (json_validate_failed); retry once without it and parse the
        # JSON object out of the reply text.
        for extra in ({"response_format": {"type": "json_object"}}, {}):
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=json.dumps({**base, **extra}).encode(), method="POST",
                headers={"Authorization": "Bearer " + key,
                         "Content-Type": "application/json",
                         "User-Agent": "LaDiscoteca"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    data = json.loads(r.read(65536).decode("utf-8", "replace"))
                content = data["choices"][0]["message"]["content"]
                break
            except urllib.error.HTTPError as e:
                if e.code != 400 or not extra:
                    raise
        m = re.search(r'\{.*\}', content or "", re.S)
        parsed = json.loads(m.group(0)) if m else {}
        t = clean_title(str(parsed.get("title") or ""))[:200]
        a = clean_artist(str(parsed.get("artist") or ""))[:200]
        if _is_packaging_artist(a):
            a = ""
        lang = str(parsed.get("language") or "").strip().lower()[:5]
        if lang not in _LANG_PROMPTS and lang != "en":
            lang = ""  # model sometimes answers "English", not a code
        if t and "http" not in t.lower():
            result = {"title": t, "artist": a, "language": lang}
            log("groq title clean: %r -> %r / %r (%s)"
                % (title[:80], t, a, lang or "?"))
    except Exception as e:
        log("groq title clean failed:", str(e)[:200])
    if len(_groq_title_cache) > 256:
        _groq_title_cache.clear()
    _groq_title_cache[cache_key] = result
    return result

def fetch_lrclib(title, artist="", duration=0, cancel_check=None):
    """Deterministic variants first; if they miss, Groq AI cleans the
    title/artist and the variants run again with the cleaned pair."""
    rec = _fetch_lrclib_variants(title, artist, duration, cancel_check)
    if rec or (cancel_check and cancel_check()):
        return rec
    cleaned = groq_clean_title(title, artist)
    if not cleaned:
        return None
    if cleaned["title"].lower() == clean_title(title).lower() \
            and cleaned["artist"].lower() == clean_artist(artist).lower():
        return None  # AI agreed with deterministic cleaning; already tried
    return _fetch_lrclib_variants(cleaned["title"], cleaned["artist"],
                                  duration, cancel_check)

def enrich_lyrics(lines, cancel_check=None):
    texts = [l["text"] for l in lines]
    # User: original + transliteration only, no translation line.
    for l in lines:
        tr = transliterate(l["text"])
        l["transliteration"] = tr[:500] if isinstance(tr, str) else ""
        l["translation"] = ""
    return lines

def whisper_lines(audio_path, cancel_check=None, lang=""):
    """Transcribe in a child process with a hard timeout. In-process
    faster-whisper cannot be killed: a pathological file held LYRICS_LOCK
    (and ~GB RAM) forever, starving every later song's lyrics.
    Audio is pre-decoded to raw 16k mono with ffmpeg and passed as a
    numpy array: faster-whisper's own decode (PyAV) is broken on the
    Chromebook (av.open metadata_errors TypeError, verified live
    2026-12-25 -- it silently returned no lyrics for every song that
    reached this fallback)."""
    raw = Path(str(audio_path) + ".whisper.raw")
    try:
        enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(audio_path),
                   "-ac", "1", "-ar", "16000", "-f", "f32le", str(raw)],
                  timeout=300, cancel_check=cancel_check)
        if enc.returncode != 0 or not raw.is_file() or raw.stat().st_size < 32000:
            log("whisper: ffmpeg decode failed rc=%s" % enc.returncode)
            return []
        code = (
            "import json,os,sys\n"
            "path,model=sys.argv[1],os.environ.get('WHISPER_MODEL') or 'tiny'\n"
            "out=[]\n"
            "try:\n"
            " import numpy as np\n"
            " audio=np.fromfile(path,dtype=np.float32)\n"
            " from faster_whisper import WhisperModel\n"
            " m=WhisperModel(model,device='cpu',compute_type='int8',cpu_threads=2)\n"
            " segs,_=m.transcribe(audio,beam_size=1,"
            "language=(sys.argv[2] or None))\n"
            " for s in segs:\n"
            "  t=(s.text or '').strip()\n"
            "  if t: out.append({'time':float(s.start or 0),'text':t[:500]})\n"
            "  if len(out)>=1000: break\n"
            "except Exception as e:\n"
            " print('faster-whisper failed: %r' % (e,),file=sys.stderr)\n"
            " try:\n"
            "  import whisper\n"
            "  r=whisper.load_model(model).transcribe(path,language=(sys.argv[2] or None))\n"
            "  out=[{'time':float(s.get('start') or 0),'text':s['text'].strip()[:500]}"
            " for s in (r.get('segments') or [])[:1000]"
            " if isinstance(s,dict) and isinstance(s.get('text'),str) and s['text'].strip()]\n"
            " except Exception as e2: print('whisper failed: %r' % (e2,),file=sys.stderr); out=[]\n"
            "print(json.dumps(out))\n")
        r = run([sys.executable, "-c", code, str(raw), lang or ""],
                timeout=WHISPER_TIMEOUT_S, max_output=4*1024*1024,
                cancel_check=cancel_check)
        if r.returncode != 0:
            log("whisper: child failed rc=%s %s"
                % (r.returncode, (r.stderr or "")[-300:])); return []
        data = json.loads((r.stdout or "[]").strip().splitlines()[-1])
        lines = [{"time": _clamp_float(x.get("time"), 0, 86400, 0),
                  "text": x["text"][:500]} for x in data[:1000]
                 if isinstance(x, dict) and isinstance(x.get("text"), str)
                 and x["text"].strip()]
        if not lines and (r.stderr or "").strip():
            log("whisper: no lines:", (r.stderr or "").strip()[-300:])
        return lines
    except Exception as e:
        log("whisper: timed out/failed:", repr(e)); return []
    finally:
        try: raw.unlink(missing_ok=True)
        except Exception: pass
def _groq_key():
    return os.environ.get("GROQ_API_KEY", "").strip()

# Whisper left to guess writes Hindi/Punjabi sounds in English letters
# ("Niklae unneke galiyon me..."), which the user rejected: lyrics must
# be in the original script, transliteration underneath. Detect the
# language from the title/artist (script first, then packaging keywords
# like "Hindi Song"/"Bollywood"/"Punjabi"), force it via the API
# language field, and seed the prompt in that script -- Whisper mirrors
# the prompt's script. Unknown stays auto-detect.
_LANG_PROMPTS = {
    "hi": "हिंदी गीत के बोल, देवनागरी लिपि में लिखे हुए।",
    "mr": "मराठी गाण्याचे शब्द, देवनागरी लिपीत।",
    "ne": "नेपाली गीतका शब्दहरू, देवनागरी लिपिमा।",
    "pa": "ਪੰਜਾਬੀ ਗੀਤ ਦੇ ਬੋਲ, ਗੁਰਮੁਖੀ ਲਿਪੀ ਵਿੱਚ ਲਿਖੇ ਹੋਏ।",
    "bn": "বাংলা গানের কথা, বাংলা লিপিতে লেখা।",
    "gu": "ગુજરાતી ગીતના શબ્દો, ગુજરાતી લિપિમાં।",
    "or": "ଓଡ଼ିଆ ଗୀତର ଶବ୍ଦ, ଓଡ଼ିଆ ଲିପିରେ।",
    "ta": "தமிழ் பாடல் வரிகள், தமிழ் எழுத்தில்।",
    "te": "తెలుగు పాట సాహిత్యం, తెలుగు లిపిలో।",
    "kn": "ಕನ್ನಡ ಹಾಡಿನ ಸಾಹಿತ್ಯ, ಕನ್ನಡ ಲಿಪಿಯಲ್ಲಿ।",
    "ml": "മലയാളം പാട്ടിന്റെ വരികൾ, മലയാളം ലിപിയിൽ।",
    "ur": "اردو گانے کے بول، اردو رسم الخط میں لکھے ہوئے۔",
    "ar": "كلمات أغنية عربية، مكتوبة بالحروف العربية.",
    "fa": "متن آهنگ فارسی، با خط فارسی نوشته شده است.",
    "ko": "한국어 노래 가사, 한글로 적혀 있습니다.",
    "ja": "日本語の歌詞、漢字と仮名で書かれています。",
    "zh": "中文歌词，用汉字写成。",
    "ru": "Слова русской песни, написанные кириллицей.",
    "uk": "Слова української пісні, написані кирилицею.",
    "el": "Στίχοι ελληνικού τραγουδιού, γραμμένοι στα ελληνικά.",
    "he": "מילות שיר בעברית, כתובות באותיות עבריות.",
    "hy": "Հայերեն երգի բառերը, գրված հայերեն տառերով։",
    "ka": "ქართული სიმღერის ტექსტი, ქართული ასოებით დაწერილი.",
    "es": "Letra de una canción en español.",
    "fr": "Paroles d'une chanson en français.",
    "de": "Liedtext auf Deutsch.",
    "it": "Testo di una canzone in italiano.",
    "pt": "Letra de uma música em português.",
}
_LANG_KEYWORDS = [
    (r'\b(hindi|bollywood)\b', "hi"), (r'\bpunjabi\b|\bbhangra\b', "pa"),
    (r'\bmarathi\b', "mr"), (r'\bnepali\b', "ne"),
    (r'\b(bengali|bangla)\b', "bn"), (r'\bgujarati\b', "gu"),
    (r'\b(odia|oriya)\b', "or"), (r'\btamil\b', "ta"),
    (r'\btelugu\b', "te"), (r'\bkannada\b', "kn"),
    (r'\bmalayalam\b', "ml"), (r'\burdu\b', "ur"),
    (r'\b(persian|farsi)\b', "fa"), (r'\barabic\b', "ar"),
    (r'\bkorean\b|\bk-?pop\b', "ko"), (r'\bjapanese\b', "ja"),
    (r'\b(chinese|mandarin|cantonese)\b', "zh"),
    (r'\brussian\b', "ru"), (r'\bukrainian\b', "uk"),
    (r'\bgreek\b', "el"), (r'\bhebrew\b', "he"),
    (r'\b(spanish|español)\b', "es"), (r'\b(french|français)\b', "fr"),
    (r'\b(german|deutsch)\b', "de"), (r'\bitalian\b', "it"),
    (r'\bportuguese\b', "pt"),
]
_SCRIPT_LANGS = [
    (r'[\u0900-\u097F]', "hi"), (r'[\u0A00-\u0A7F]', "pa"),
    (r'[\u0980-\u09FF]', "bn"), (r'[\u0A80-\u0AFF]', "gu"),
    (r'[\u0B00-\u0B7F]', "or"), (r'[\u0B80-\u0BFF]', "ta"),
    (r'[\u0C00-\u0C7F]', "te"), (r'[\u0C80-\u0CFF]', "kn"),
    (r'[\u0D00-\u0D7F]', "ml"), (r'[\uAC00-\uD7A3]', "ko"),
    (r'[\u3040-\u30FF]', "ja"), (r'[\u4E00-\u9FFF]', "zh"),
    (r'[\u0370-\u03FF]', "el"), (r'[\u0590-\u05FF]', "he"),
    (r'[\u0530-\u058F]', "hy"), (r'[\u10A0-\u10FF]', "ka"),
    (r'[\u0400-\u04FF]', "ru"),
]
def detect_lyrics_language(title, artist=""):
    text = "%s %s" % (title or "", artist or "")
    low = text.lower()
    # Keywords first for scripts shared by several languages
    # (Devanagari hi/mr/ne, Arabic ur/ar/fa, Cyrillic ru/uk).
    for pat, lang in _LANG_KEYWORDS:
        if re.search(pat, low):
            return lang
    for pat, lang in _SCRIPT_LANGS:
        if re.search(pat, text):
            return lang
    if re.search(r'[\u0600-\u06FF]', text):
        return "ur"  # Arabic script, no keyword: Urdu likeliest here
    return ""

def _lines_from_words(words):
    """Word timestamps -> karaoke lines. Segment timestamps gave one
    45s line with the hook repeated ~12x; split on pauses, length and
    sentence punctuation instead."""
    lines, cur, cur_start, prev_end = [], [], None, None
    def flush():
        if cur:
            lines.append({"time": _clamp_float(cur_start, 0, 86400, 0),
                          "text": " ".join(cur)[:500]})
    for w in words[:8000]:
        if not isinstance(w, dict):
            continue
        word = str(w.get("word") or "").strip()
        start = _clamp_float(w.get("start"), 0, 86400, -1)
        end = _clamp_float(w.get("end"), 0, 86400, start)
        if not word or start < 0:
            continue
        if cur and (start - (prev_end or start) > 1.0
                    or len(cur) >= 7
                    or start - cur_start > 6):
            flush(); cur, cur_start = [], None
        if cur_start is None:
            cur_start = start
        cur.append(word)
        prev_end = end
        if word.endswith((".", "!", "?", "।", "॥", "۔")) and len(cur) >= 3:
            flush(); cur, cur_start = [], None
    flush()
    return lines

def groq_whisper_lines(audio_path, duration=0, title="", artist="",
                       cancel_check=None):
    """Groq Whisper (cloud) lyrics fallback: after LRCLIB + YouTube
    captions, before local Whisper. Fast and no CPU/RAM contention with
    stripping, so it runs even while a strip is in progress. Key ONLY
    from GROQ_API_KEY in ~/.config/la-discoteca.env, never logged.
    Any failure returns [] and local Whisper still gets its turn."""
    key = _groq_key()
    if not key:
        return []
    started = mono()
    tmp = None
    try:
        src = Path(audio_path)
        if not src.is_file():
            return []
        # Groq upload cap is 25MB on the free tier: compress big files
        # to mono 64k MP3 first (plenty for transcription).
        if src.stat().st_size > 24 * 1024 * 1024:
            tmp = src.parent / "groq-tmp.mp3"
            enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
                       "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "64k",
                       str(tmp)], timeout=300, cancel_check=cancel_check)
            if enc.returncode != 0 or not tmp.is_file() \
                    or tmp.stat().st_size > 24 * 1024 * 1024:
                log("groq whisper: file too large even compressed")
                return []
            src = tmp
        lang = detect_lyrics_language(title, artist)
        # Turbo is distilled and noticeably worse on Hindi/Punjabi;
        # full large-v3 in the cloud is still seconds. Env overrides.
        model = (os.environ.get("GROQ_WHISPER_MODEL", "").strip()
                 or ("whisper-large-v3" if lang and lang != "en"
                     else "whisper-large-v3-turbo"))
        boundary = "----discoteca" + hashlib.sha256(os.urandom(16)).hexdigest()
        def field(name, value):
            return ("--%s\r\nContent-Disposition: form-data; name=\"%s\""
                    "\r\n\r\n%s\r\n" % (boundary, name, value)).encode()
        body = field("model", model)
        body += field("response_format", "verbose_json")
        body += field("timestamp_granularities[]", "segment")
        body += field("timestamp_granularities[]", "word")
        body += field("temperature", "0")
        if lang:
            body += field("language", lang)
        # Prompt in the song's own script: Whisper mirrors it, which is
        # what stops Hindi coming back in English letters.
        prompt = _LANG_PROMPTS.get(lang, "")
        name = (clean_title(title) + " " + clean_artist(artist)).strip()
        if name and not lang:
            prompt = name
        if prompt:
            body += field("prompt", prompt[:200])
        body += ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
                 "filename=\"%s\"\r\nContent-Type: audio/mpeg\r\n\r\n"
                 % (boundary, src.name)).encode() + src.read_bytes()
        body += ("\r\n--%s--\r\n" % boundary).encode()
        result = {}
        def _post():
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                data=body, method="POST",
                headers={"Authorization": "Bearer " + key,
                         "Content-Type": "multipart/form-data; boundary="
                         + boundary, "User-Agent": "LaDiscoteca"})
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    result["info"] = json.loads(
                        r.read(8 * 1024 * 1024).decode("utf-8", "replace")
                        or "{}")
            except urllib.error.HTTPError as e:
                try:
                    result["err"] = "HTTP %s %s" % (
                        e.code, e.read(500).decode("utf-8", "replace"))
                except Exception:
                    result["err"] = "HTTP %s" % e.code
            except Exception as e:
                result["err"] = str(e)[:200]
        th = threading.Thread(target=_post, daemon=True)
        th.start()
        while th.is_alive():
            th.join(2)
            if cancel_check and cancel_check():
                log("groq whisper: cancelled")
                return []
            if mono() - started > 330:
                log("groq whisper: timed out")
                return []
        if "info" not in result:
            log("groq whisper failed:", str(result.get("err"))[:300])
            return []
        lines = _lines_from_words(result["info"].get("words") or [])
        segs = result["info"].get("segments") or []
        if lines:
            log("groq whisper: %d lines in %.0fs (model %s, lang %s)"
                % (len(lines), mono() - started, model, lang or "auto"))
            return lines[:1000]
        lines = []
        for s in segs[:1000]:
            if not isinstance(s, dict):
                continue
            text = str(s.get("text") or "").strip()
            if not text:
                continue
            if isinstance(s.get("no_speech_prob"), (int, float)) \
                    and s["no_speech_prob"] > 0.9:
                continue
            lines.append({"time": _clamp_float(s.get("start"), 0, 86400, 0),
                          "text": text[:500]})
        log("groq whisper: %d lines in %.0fs (model %s, lang %s)"
            % (len(lines), mono() - started, model, lang or "auto"))
        return lines
    except Exception as e:
        log("groq whisper failed:", str(e)[:200])
        return []
    finally:
        if tmp is not None:
            try: tmp.unlink(missing_ok=True)
            except Exception: pass
def parse_vtt(path):
    """Block parser. The old line parser turned NOTE blocks, cue numbers and
    mm:ss timestamps into lyric lines, and dropped fractional seconds."""
    lines = []
    # A subtitle file is normally KBs; never read an unbounded one into RAM.
    with open(path, "rb") as fh:
        raw = fh.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        return []
    text = raw.decode("utf-8", "replace")
    for block in re.split(r'\n\s*\n', text):
        rows = [r.strip() for r in block.splitlines() if r.strip()]
        if not rows or rows[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        stamp_at = next((i for i, r in enumerate(rows) if '-->' in r), None)
        if stamp_at is None:
            continue
        m = re.match(r'(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)\s*-->', rows[stamp_at])
        if not m:
            continue
        if len(m.group(1) or "") > 6 or len(m.group(2)) > 6 or len(m.group(3)) > 12:
            continue
        t = _clamp_float((int(m.group(1)) * 3600 if m.group(1) else 0)
                         + int(m.group(2)) * 60 + float(m.group(3)), 0, 86400, 0)
        cue = html.unescape(' '.join(re.sub(r'<[^>]+>', '', r).strip() for r in rows[stamp_at + 1:]))
        cue = re.sub(r'\s+', ' ', cue).strip()
        if cue and (not lines or lines[-1]["text"] != cue):
            lines.append({"time": t, "text": cue[:500]})
            if len(lines) >= 1000:
                break
    # TV binary-searches by time: cues must be sorted even if the file
    # listed them out of order.
    return sorted(lines, key=lambda l: l["time"])

# ---------------- processing pipeline ----------------
def yt_id(url):
    if not isinstance(url, str): return None
    try: u = urllib.parse.urlparse(url.strip())
    except Exception: return None
    host = (u.hostname or "").lower()
    if host not in ("youtube.com","www.youtube.com","m.youtube.com","music.youtube.com","youtu.be","www.youtu.be",
                    "youtube-nocookie.com","www.youtube-nocookie.com"):
        return None
    vid = None
    if host.endswith("youtu.be"):
        vid = u.path.strip("/").split("/")[0]
    elif u.path == "/watch":
        vid = urllib.parse.parse_qs(u.query).get("v", [None])[0]
    else:
        m = re.match(r'/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})', u.path)
        vid = m.group(1) if m else None
    return vid if vid and re.fullmatch(r'[A-Za-z0-9_-]{11}', vid) else None

def yt_reject_reason(url):
    """Specific message for YouTube links that are not one song, else None.
    A watch link with &list= plays just that song (--no-playlist)."""
    if not isinstance(url, str) or yt_id(url):
        return None
    try:
        u = urllib.parse.urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if "youtube" not in host and "youtu.be" not in host:
        return None
    q = urllib.parse.parse_qs(u.query)
    if u.path == "/playlist" or (q.get("list") and not q.get("v")):
        return ("That is a playlist link. Press Queue to add its songs, "
                "or open one song in the playlist and paste its link.")
    if u.path.startswith(("/channel/", "/@", "/user/", "/c/")):
        return "That is a channel link, not a song. Paste the link to the song itself."
    if u.path.startswith("/clip/"):
        return "That is a YouTube clip link, not the full song. Paste the original video link."
    if u.path.startswith("/results"):
        return "That is a search-results link, not a song. Open the song and paste its link."
    return None
def yt_url(vid):
    return "https://www.youtube.com/watch?v=" + vid

# Clean the persisted library once at boot (now that yt_id exists for
# _clean_entry): malformed/duplicate entries used to count towards the
# favourites cap, so a corrupt file could make favouriting impossible
# while /library showed an empty list.
for _key, _cap in (("history", HISTORY_MAX), ("favourites", FAVOURITES_MAX)):
    _cleaned, _seen = [], set()
    for _e in _LIBRARY.get(_key) or []:
        _c = _clean_entry(_e)
        if _c and _c["id"] not in _seen:
            _seen.add(_c["id"]); _cleaned.append(_c)
        if len(_cleaned) >= _cap:
            break
    _LIBRARY[_key] = _cleaned
del _key, _cap, _cleaned, _seen

def yt_playlist_id(url):
    if not isinstance(url, str): return None
    try: u = urllib.parse.urlparse(url.strip())
    except Exception: return None
    host = (u.hostname or "").lower()
    if host not in ("youtube.com","www.youtube.com","m.youtube.com","music.youtube.com"):
        return None
    q = urllib.parse.parse_qs(u.query)
    pid = (q.get("list") or [None])[0]
    if pid and re.fullmatch(r'[A-Za-z0-9_-]{10,64}', pid):
        return pid
    return None

def _ytdlp_base():
    return (["yt-dlp"] if shutil.which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]) + ["--ignore-config"]

def _flat_entries(args, timeout=45):
    """yt-dlp metadata only (--flat-playlist): never downloads audio.
    Returns (entries, playlist_title, error_message)."""
    if not deps_cached().get("yt_dlp"):
        return None, "", "yt-dlp is not installed on the server, so search/playlists cannot work. Paste a song link or upload a file instead."
    # Do not queue behind a running search: the waiting client times out
    # long before its turn, yet its yt-dlp would still run (and threads
    # pile up unboundedly under repeated taps / a second controller).
    if not SEARCH_LOCK.acquire(timeout=0.2):
        return None, "", "Another search or playlist is already running on the server. Wait a few seconds, then try again."
    try:
        r = run(_ytdlp_base() + ["--flat-playlist", "--dump-single-json",
                                 "--no-warnings", "--socket-timeout", "20",
                                 "--ignore-errors"] + args, timeout=timeout,
                max_output=8 * 1024 * 1024)  # whole JSON, not just a tail
    finally:
        SEARCH_LOCK.release()
    try:
        data = json.loads(r.stdout or "")
    except Exception:
        data = None
    if not isinstance(data, dict):
        return None, "", friendly_ytdlp_error((r.stderr or "") + (r.stdout or ""))
    entries = data.get("entries")
    if entries is None and data.get("id"):
        entries = [data]
    if not isinstance(entries, list):
        return None, "", "YouTube returned no songs for that. Check the link/words and try again."
    title = data.get("title")
    return entries, title[:200] if isinstance(title, str) else "", None

def _entry_song(e):
    if not isinstance(e, dict):
        return None
    vid = e.get("id")
    if not (isinstance(vid, str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', vid)):
        vid = yt_id(e.get("url") or e.get("webpage_url") or "")
    if not vid:
        return None
    if e.get("availability") in ("private", "needs_auth", "premium_only", "subscriber_only"):
        return None
    if e.get("is_live") or e.get("live_status") in ("is_live", "is_upcoming"):
        return None
    dur = _clamp_duration(e.get("duration"))
    if MAX_DURATION_S and dur and dur > MAX_DURATION_S:
        return None
    title = e.get("title") if isinstance(e.get("title"), str) else ""
    if title.strip().lower() in ("[private video]", "[deleted video]", ""):
        return None
    artist = next((e[k] for k in ("artist", "uploader", "channel")
                   if isinstance(e.get(k), str) and e[k]), "")
    return {"id": vid, "url": yt_url(vid), "title": _truncate(title, TITLE_MAX),
            "artist": _truncate(artist, ARTIST_MAX), "duration": dur}

_search_cache = {}
def search_youtube(query, limit=8):
    query = re.sub(r'\s+', ' ', str(query or "")).strip()[:120]
    if len(query) < 2:
        return None, "Type at least 2 characters to search."
    limit = int(_clamp_float(limit, 1, 12, 8))
    key = (query.lower(), limit)
    hit = _search_cache.get(key)
    if hit and time.time() - hit[0] < 300:
        # Copy: the /search handler stamps "favourite" onto each result,
        # which used to mutate the cached dicts and go stale/wrong.
        return [dict(s) for s in hit[1]], None
    entries, _t, err = _flat_entries(["--playlist-end", str(limit),
                                      "--", "ytsearch%d:%s" % (limit, query)])
    if err:
        return None, err
    songs, seen = [], set()
    for e in entries:
        s = _entry_song(e)
        if s and s["id"] not in seen:
            seen.add(s["id"]); songs.append(s)
    if not songs:
        return None, "No playable songs found for “%s”. Try different words, or paste a link." % query
    if len(_search_cache) > 50:
        _search_cache.clear()
    _search_cache[key] = (time.time(), [dict(s) for s in songs])
    return songs, None

def expand_playlist(url):
    pid = yt_playlist_id(url)
    if not pid:
        return None, "", "That does not look like a YouTube playlist link."
    entries, title, err = _flat_entries(
        ["--playlist-end", str(PLAYLIST_FETCH_MAX), "--",
         "https://www.youtube.com/playlist?list=" + pid], timeout=60)
    if err:
        return None, "", err
    songs, seen = [], set()
    for e in entries:
        s = _entry_song(e)
        if s and s["id"] not in seen:
            seen.add(s["id"]); songs.append(s)
    if not songs:
        return None, title, "That playlist has no playable songs (private, live, deleted or too long ones are skipped)."
    return songs, title, None

_active_procs = set()
_active_procs_lock = threading.Lock()
_shutting_down = threading.Event()

def _kill_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except Exception:
        try:
            proc.send_signal(sig)
        except Exception:
            pass

def terminate_active_procs(sig=signal.SIGTERM):
    """Restarting the server (tmux kill-session / SIGTERM) used to orphan
    Demucs/yt-dlp: start_new_session puts them outside the tmux pane's
    process group, so they kept eating RAM/disk alongside the new server."""
    with _active_procs_lock:
        procs = list(_active_procs)
    for proc in procs:
        if proc.poll() is None:
            _kill_group(proc, sig)
    return len(procs)

def run(cmd, timeout=1800, cancel_check=None, max_output=512 * 1024, env_extra=None):
    """subprocess with timeout + cooperative cancellation. Without this,
    pressing Next / Play during a download or Demucs left the old job holding
    JOB_LOCK for up to 30 minutes while the new song waited behind it.
    Output is drained by reader threads keeping only the last max_output
    bytes: the old temp-file version let 30 minutes of Demucs/yt-dlp spew
    grow without bound on disk (or tmpfs RAM). Callers only use the tail,
    except --dump-single-json, which passes a larger cap."""
    class R: pass
    r = R(); r.returncode = -1; r.stdout = ""; r.stderr = ""
    try:
        timeout = max(1.0, min(float(timeout), 86400.0))
    except Exception:
        timeout = 1800.0
    try:
        # stdin DEVNULL: a child prompting on the server's terminal (yt-dlp
        # overwrite/auth questions) hung until the timeout and ate input.
        child_env = {k: v for k, v in os.environ.items()
                     if k not in ("LA_DISCOTECA_PIN",)
                     and not re.search(r'(?i)(secret|token|password|passwd|api[_-]?key|access[_-]?key|credential|private[_-]?key|cookie|bearer)', k)}
        if env_extra:
            child_env.update(env_extra)
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, env=child_env)
    except Exception as e:
        r.stderr = str(e); return r
    with _active_procs_lock:
        _active_procs.add(proc)
    tails = {}
    def drain(stream, key):
        # Deque of chunks, not a bytearray with front-deletes: trimming a
        # 512KB-8MB bytearray on every 64KB chunk is O(n^2) memmove when a
        # child spews (Demucs/yt-dlp progress for minutes).
        from collections import deque
        chunks, lock, total = deque(), threading.Lock(), [0]
        tails[key] = (chunks, lock, total)
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    break
                with lock:
                    chunks.append(chunk); total[0] += len(chunk)
                    while total[0] > max_output:
                        excess = total[0] - max_output
                        if len(chunks[0]) <= excess:
                            total[0] -= len(chunks.popleft())
                        else:
                            # Keep exactly the last max_output bytes.
                            chunks[0] = chunks[0][excess:]
                            total[0] = max_output
        except Exception:
            pass
        finally:
            try: stream.close()
            except Exception: pass
    readers = [threading.Thread(target=drain, args=(proc.stdout, "out"), daemon=True),
               threading.Thread(target=drain, args=(proc.stderr, "err"), daemon=True)]
    try:
        for t in readers:
            t.start()
    except Exception as e:
        _kill_group(proc, signal.SIGKILL)
        with _active_procs_lock:
            _active_procs.discard(proc)
        r.stderr = "could not start output reader: %s" % e
        return r
    cancelled = timed_out = False
    try:
        deadline = mono() + timeout
        while True:
            rc = proc.poll()
            if rc is not None:
                r.returncode = rc
                break
            try:
                cancelled = _shutting_down.is_set() or bool(cancel_check and cancel_check())
            except Exception:
                cancelled = _shutting_down.is_set()
            if cancelled or mono() >= deadline:
                timed_out = not cancelled
                _kill_group(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                # Leader exit is not group exit: a grandchild ignoring
                # SIGTERM would overlap the next job / write into stems
                # being deleted. SIGKILL the whole group, then wait for
                # it to actually be empty (bounded).
                _kill_group(proc, signal.SIGKILL)
                _grace = mono() + 3
                while mono() < _grace:
                    try:
                        os.killpg(proc.pid, 0)
                    except Exception:
                        break
                    time.sleep(0.1)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass  # D-state zombie: never hang JOB_LOCK on it
                r.returncode = -2 if cancelled else -1
                break
            time.sleep(0.2)
    finally:
        with _active_procs_lock:
            _active_procs.discard(proc)
    # Readers end at EOF once the process group is gone. A grandchild that
    # escaped the group and holds the pipe must not hang the caller: take
    # whatever tail has arrived after a short grace.
    for t in readers:
        t.join(timeout=2)
    def tail(key):
        chunks, lock, total = tails.get(key, ((), threading.Lock(), [0]))
        with lock:
            data = b"".join(chunks)
        return data[-max_output:].decode("utf-8", "replace")
    r.stdout, r.stderr = tail("out"), tail("err")
    if cancelled or timed_out:
        r.stderr += ("\ncancelled" if cancelled
                     else "\ntimed out after %ss" % int(timeout))
    return r

_pot_at = [0.0, False]
def pot_ok():
    # /health is polled every 3s by TV + controller; do not ping per poll.
    if mono() - _pot_at[0] < 15:
        return _pot_at[1]
    _pot_at[0] = mono()  # claim first: no health thundering herd
    try:
        with urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=2) as r:
            _pot_at[1] = r.status == 200
    except Exception:
        _pot_at[1] = False
    _pot_at[0] = mono()
    return _pot_at[1]

def free_ram_mb():
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 99999

def atomic_write(path, text):
    # Unique tmp: lyrics + meta writers for the same folder used to share
    # one .tmp name and could replace each other's half-written file.
    tmp = path.with_name("%s.%d-%d-%d.tmp" % (path.name, os.getpid(),
                                              threading.get_ident(), time.time_ns()))
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except Exception:
            pass
    finally:
        tmp.unlink(missing_ok=True)

def atomic_copy(src, dest):
    """Copy via tmp+replace: a crash/power cut mid-copy must not leave a
    truncated file that later passes valid_audio (duration > 1s) forever."""
    tmp = dest.with_name("%s.%d-%d-%d.tmp" % (dest.name, os.getpid(),
                                              threading.get_ident(), time.time_ns()))
    try:
        shutil.copyfile(src, tmp)
        with open(tmp, 'rb+') as fh: os.fsync(fh.fileno())
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)

def is_terminal_ytdlp_error(out):
    """Errors no other player client will fix: retrying them 3x just wastes
    minutes and draws rate limits. 403/429/format errors are NOT terminal."""
    o = (out or "").lower()
    return any(k in o for k in (
        "private video", "age-restrict", "confirm your age", "members-only",
        "join this channel", "available in your country", "blocked it in your country",
        "copyright", "live event will begin", "premieres in", "premiere will begin",
        "does not pass filter", "video unavailable", "no longer available",
        "has been removed", "account associated with this video has been terminated"))

def friendly_ytdlp_error(out):
    o = (out or "").lower()
    # Specific causes first: age/private errors often also mention 403, and
    # the old order blamed the PO-token provider for all of them.
    if "does not pass filter" in o:
        return ("That looks like a live stream or a very long video (over %d minutes), "
                "so it was not downloaded. Paste a normal song video instead."
                % (MAX_DURATION_S // 60 or 60))
    if "live event will begin" in o or "premieres in" in o or "premiere will begin" in o:
        return "That is a live stream / premiere that has not started yet. Try again after it finishes, or paste another upload."
    if "age" in o and ("restrict" in o or "confirm" in o):
        return "That video is age-restricted and needs a signed-in account. Try another upload of the song."
    if "private video" in o: return "That video is private, so it cannot be downloaded."
    if "members-only" in o or "join this channel" in o:
        return "That video is members-only. Try another upload of the song."
    if "available in your country" in o or "blocked it in your country" in o:
        return "That video is blocked in this country. Try another upload of the song."
    if "copyright" in o:
        return "That video is blocked for copyright. Try another upload of the song."
    if "confirm you're not a bot" in o or "confirm you’re not a bot" in o:
        return ("YouTube is asking the server to prove it is not a bot. Restart the stack "
                "with start.sh, wait a few minutes, then retry. Cached songs still play.")
    if "unavailable" in o or "removed" in o or "not available" in o:
        return "That video is unavailable/removed. Check the link or try another upload."
    if "403" in o or "forbidden" in o:
        return ("YouTube blocked the download (403). The PO-token provider may be down "
                "(health check shows pot), or YouTube wants cookies. Restart the stack with start.sh, then retry.")
    if "429" in o or "too many requests" in o:
        return "YouTube rate-limited us (429). Wait a few minutes, then retry. Cached songs still play."
    if "timed out" in o or "timeout" in o:
        return "Download timed out - check the server internet connection, then retry."
    return "Download failed: " + (out or "unknown error")[-300:]

def _keep_ids(extra=()):
    """Snapshot of cache folders that must survive cleanup. Caller: any
    thread; takes LOCK itself so queue/song cannot change mid-iteration."""
    with LOCK:
        keep = set(extra) | {yt_id(q.get("url") or "") for q in STATE["queue"]}
        _locals = [str(q["local_file"]) for q in STATE["queue"] if q.get("local_file")]
        if STATE.get("song"):
            keep.add(STATE["song"].get("id"))  # never delete what TV is playing
        if STATE.get("_processing_key"):
            keep.add(STATE["_processing_key"])
        keep |= set(_lyrics_inflight)  # never evict a folder Whisper is reading
        keep |= set(_STRIPPING)  # never evict a folder being stripped
        keep |= {k for k in _PREFETCHING if safe_sid(k)}  # prefetch in flight
    for _lf in _locals:  # hashing up to 200MB must not hold LOCK
        _p = DATA / "inbox" / Path(_lf).name
        if _p.is_file(): keep.add(local_sid(_p))
    with _STREAMS_LOCK:
        keep |= {sid for sid, n in _STREAMS.items() if n > 0}
    return keep

def cleanup_cache(keep_ids=(), startup=False):
    if not _CLEANUP_LOCK.acquire(blocking=False):
        return  # another scan is already evicting; two scans race rmtree
    try:
        _cleanup_cache(keep_ids, startup)
    finally:
        _CLEANUP_LOCK.release()

def _cleanup_cache(keep_ids=(), startup=False):
    """Cap cache size; delete least-recently-played folders first.
    Folder mtime is touched on every play (see _process_song), so a song
    replayed weekly is not evicted ahead of a one-off played yesterday.
    startup=True (after binding, so no other copy is running): leftover
    .part/.tmp files, Demucs stem dirs and half-finished uploads from a
    killed server are definitely abandoned and go immediately; during
    normal running they must be an hour old first, so nothing in flight
    is touched. Without this sweep a crashed download/separation leaked
    its partial files until the whole song was evicted."""
    try:
        now = time.time()
        def stale(path):
            try:
                return startup or now - path.lstat().st_mtime > 3600
            except Exception:
                return False
        # Abandoned uploads: inbox is staging, not storage. Keep queued ones.
        inbox = DATA / "inbox"
        if inbox.is_dir() and not inbox.is_symlink():
            with LOCK:
                queued_names = {Path(str(q.get("local_file") or "")).name
                                for q in STATE["queue"]}
            for f in inbox.iterdir():
                try:
                    if f.name.startswith(".upload-") and f.name.endswith(".tmp"):
                        if stale(f):
                            f.unlink(missing_ok=True)
                            log("inbox cleanup removed partial upload", f.name)
                    elif f.is_file() and not f.is_symlink() \
                            and f.name not in queued_names \
                            and now - f.stat().st_mtime > 7 * 86400:
                        f.unlink(missing_ok=True); log("inbox cleanup removed", f.name)
                except Exception:
                    pass
        # Only song-cache folders are evictable: anything else someone put
        # in DATA must never be rmtree'd by a size cap. A symlinked folder
        # is not ours either (rmtree would refuse it and fail every cleanup).
        entries = list(DATA.iterdir())
        folders = [d for d in entries
                   if d.is_dir() and not d.is_symlink() and safe_sid(d.name)]
        # Never stale-sweep an in-use folder: a >1h Demucs run (raised
        # timeout) or a stuck atomic write must not have its stems/tmp
        # deleted under it. Startup keep-set is empty, so crash leftovers
        # still go then. mdx_*.raw (63MB/3min each) leaked forever before:
        # they matched no stale pattern and delete-after-done skipped them.
        keep_now = set() if startup else _keep_ids(keep_ids)
        for d in folders:
            if d.name in keep_now:
                continue
            try:
                for child in list(d.iterdir()):
                    try:
                        if not stale(child):
                            continue
                        if child.name == "demucs" and child.is_dir() \
                                and not child.is_symlink():
                            shutil.rmtree(child, ignore_errors=True)
                            log("cache cleanup removed stale stems", d.name)
                        elif (child.is_file() or child.is_symlink()) and (
                                child.name.endswith((".tmp", ".part", ".ytdl"))
                                or ".part-" in child.name
                                or child.name in ("mdx_in.raw", "mdx_out.raw",
                                                  "seg_in.wav", "seg_raw.mp3",
                                                  "seg_tail.mp3")
                                or re.fullmatch(r"instrumental\.(seg|prog)\d+\.mp3(\.ok)?",
                                                child.name)):
                            child.unlink(missing_ok=True)
                    except Exception:
                        pass
            except Exception:
                pass
        for f in entries:
            if f.name.startswith(".evict-") and f.is_dir() and stale(f):
                shutil.rmtree(f, ignore_errors=True)
        for f in entries:  # settings/library atomic-write leftovers
            try:
                if f.is_file() and f.name.endswith(".tmp") and stale(f):
                    f.unlink(missing_ok=True)
            except Exception:
                pass
        def size(d):
            total = 0
            for f in d.rglob("*"):
                try:
                    if f.is_file() and not f.is_symlink():
                        total += f.stat().st_size
                except Exception:
                    pass  # file vanished mid-scan (streaming/cleanup race)
            return total
        sizes = {d.name: size(d) for d in folders}  # scan once, not per eviction
        total = sum(sizes.values())
        if total <= CACHE_MAX_BYTES: return
        def mtime(d):
            try:
                return d.stat().st_mtime
            except Exception:
                return 0  # vanished mid-scan: evicting it is a no-op
        for d in sorted(folders, key=mtime):
            if total <= CACHE_MAX_BYTES: break
            # Re-check at delete time: a song queued/started while we were
            # scanning must not be deleted from under the pipeline.
            # Check + rename atomically under LOCK: process_song/queue set
            # their keep markers under LOCK, so a song queued/started in
            # the gap can no longer have its folder deleted under it.
            # Rename first: new openers then miss cleanly instead of
            # opening files mid-rmtree.
            trash = None
            with LOCK:
                if d.name in _keep_ids(keep_ids): continue
                trash = DATA / (".evict-%s-%d" % (d.name, time.time_ns()))
                try: os.rename(d, trash)
                except OSError: continue
            total -= sizes.get(d.name, 0)
            shutil.rmtree(trash, ignore_errors=True)
            log("cache cleanup removed", d.name)
    except Exception as e:
        log("cache cleanup failed:", e)

def ffprobe_available():
    return bool(shutil.which("ffprobe"))

def probe_duration(path):
    if not ffprobe_available():
        return 0
    try:
        r = run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(path)], timeout=30)
        if r.returncode != 0:
            return 0
        return _clamp_duration(r.stdout.strip())
    except Exception:
        return 0

def duration_close(probed, expected):
    """Truncation check: probed length within 10s or 5% of the metadata
    duration (whichever is larger). Unknown on either side is NOT close:
    a failed download/separation must prove itself some other way."""
    probed, expected = _clamp_duration(probed), _clamp_duration(expected)
    return bool(probed and expected
                and abs(probed - expected) <= max(10.0, expected * 0.05))

def _discard_audio(path):
    try: path.unlink(missing_ok=True)
    except Exception: pass
    try: path.with_name(path.name + ".ok").unlink(missing_ok=True)
    except Exception: pass

def _marker_parts(path):
    """Read the .ok marker, capped: it should be ~30 bytes, and a corrupt
    multi-MB marker must not be read whole on every replay."""
    try:
        with open(path.with_name(path.name + ".ok"), "rb") as fh:
            return fh.read(256).decode("utf-8", "replace").split()
    except Exception:
        return []

def _write_marker(path, stamp, dur):
    try:
        atomic_write(path.with_name(path.name + ".ok"), "%s %.3f" % (stamp, dur))
    except Exception:
        pass

def valid_audio(path, min_bytes=2000, write_marker=True):
    """ffprobe on every replay made cached songs feel slow (original +
    instrumental = 2 probes). A marker keyed by size+mtime_ns remembers a
    pass (and the probed duration, for truncation checks); any rewrite
    changes mtime and forces a re-probe."""
    try:
        if not path or not path.is_file(): return False
        st = path.stat()
        if st.st_size < min_bytes: return False
        stamp = "%d-%d" % (st.st_size, st.st_mtime_ns)
        if _marker_parts(path)[:1] == [stamp]: return True
        with path.open("rb") as fh: head = fh.read(64)
        # HTML error page cached as audio (allow BOM/leading whitespace).
        if head.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"<": return False
        if not ffprobe_available():
            # No ffprobe: an existing non-trivial, non-HTML file is treated
            # as valid rather than discarding the whole cache / every upload.
            # No .ok marker: once ffprobe appears, the file gets probed.
            return True
        dur = probe_duration(path)
        if dur <= 0: return False
        if write_marker:
            _write_marker(path, stamp, dur)
        return True
    except Exception:
        return False

def probed_duration_cached(path):
    """probe_duration, reusing the duration valid_audio stored in the .ok
    marker so truncation checks do not re-probe on every replay."""
    stamp = None
    try:
        st = path.stat()
        stamp = "%d-%d" % (st.st_size, st.st_mtime_ns)
        parts = _marker_parts(path)
        if parts[:1] == [stamp] and len(parts) > 1:
            dur = _clamp_duration(parts[1])
            if dur:
                return dur
    except Exception:
        stamp = None
    dur = probe_duration(path)
    if dur and stamp:
        _write_marker(path, stamp, dur)
    return dur

_AUDIO_EXTS = (".mp3", ".m4a", ".opus", ".ogg", ".flac", ".wav", ".webm")
def find_original(folder):
    """Deterministic pick: glob order is arbitrary, so a leftover
    original.webm could shadow the converted original.mp3 forever."""
    for ext in _AUDIO_EXTS:
        p = folder / ("original" + ext)
        if p.is_file(): return p
    return None

LYRICS_NONE_TTL_S = 2 * 3600
def _valid_lyrics_data(raw, allow_none=False):
    """Validate lyrics JSON bytes (already read, capped by the caller)."""
    try:
        if len(raw) > 2 * 1024 * 1024:
            return False  # never hand the TV a multi-MB lyrics payload
        d = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(d, dict):
            return False
        lines = d.get("lines")
        if allow_none and lines == [] and d.get("source") == "none":
            # Records written before the local-Whisper decode fix (and
            # before a Groq key existed) say "none" for songs that do
            # have lyrics: only trust records from the current builder,
            # and only if Groq was tried when a key is configured.
            if d.get("lyrics_v") != 5:
                return False
            if _groq_key() and not d.get("groq_tried"):
                return False
            fetched = _clamp_float(d.get("fetched_at"), 0, 4102444800, 0)
            return 0 <= time.time() - fetched < LYRICS_NONE_TTL_S
        if d.get("lyrics_v") != 5:
            # Old records may be Roman-script Groq guesses or the wrong
            # version's LRCLIB lyrics (original vs cover): rebuild.
            return False
        def _time_ok(v):
            return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)
                                 and v == v and abs(v) != float("inf") and 0 <= v <= 86400)
        return isinstance(lines, list) and bool(lines) and len(lines) <= 1000 and all(
            isinstance(l, dict) and isinstance(l.get("text"), str) and l["text"].strip()
            and len(l["text"]) <= 1000 and _time_ok(l.get("time")) for l in lines)
    except Exception:
        return False

def valid_lyrics_file(path, allow_none=False):
    """allow_none: a fresh 'no lyrics found' record also counts as done, so
    replaying an instrumental does not re-run LRCLIB+Whisper every time.
    It expires, because the first failure may just be a network drop."""
    try:
        with open(path, "rb") as fh:
            return _valid_lyrics_data(fh.read(2 * 1024 * 1024 + 1), allow_none)
    except Exception:
        return False

_lyrics_inflight = set()
def build_lyrics(folder, sid, title, artist, duration, original, local):
    """Background only: LRCLIB/VTT/Whisper/translation can take minutes and
    must never delay playback. Serialised so Whisper cannot OOM alongside
    itself. The _lyrics_inflight reservation is held by _queue_lyrics."""
    try:
        _build_lyrics(folder, sid, title, artist, duration, original, local)
    finally:
        with LOCK: _lyrics_inflight.discard(sid)

def _queue_lyrics(folder, sid, title, artist, duration, original, local):
    """Reserve _lyrics_inflight synchronously, then spawn the builder.
    Deduped so replaying/queueing the same song five times does not stack
    five threads behind LYRICS_LOCK re-checking the same file. Reserving
    before the spawn (like queue_strip does for _STRIPPING) lets the
    pause-until-ready waiter treat "not inflight" as "builder finished",
    never as "builder thread has not started yet". Returns True if a
    build is running/queued for this song."""
    with LOCK:
        if sid in _lyrics_inflight:
            return True
        _lyrics_inflight.add(sid)
    if not _start_thread(build_lyrics,
                         args=(folder, sid, title, artist, duration,
                               original, local)):
        with LOCK: _lyrics_inflight.discard(sid)
        return False
    return True

def _schedule_lyrics_retry(folder, sid, title, artist, duration, original,
                           local, deadline=None):
    """Whisper deferred (strip running / low RAM): retry in the
    background once contention clears, instead of only on next play.
    Bounded (15 min) and relevance-checked so a skipped song's retry
    cannot resurrect Whisper for a song nobody is listening to."""
    deadline = deadline or (mono() + 900)
    def _retry():
        if mono() > deadline or _shutting_down.is_set():
            return
        with LOCK:
            relevant = (sid == (STATE.get("song") or {}).get("id")
                        or sid == STATE.get("_processing_key")
                        or any(sid == yt_id(q.get("url") or "")
                               for q in STATE["queue"]))
            busy = sid in _lyrics_inflight or bool(_STRIPPING)
        if not relevant:
            return
        if valid_lyrics_file(folder / "lyrics.json", allow_none=True):
            return
        if busy:
            _schedule_lyrics_retry(folder, sid, title, artist, duration,
                                   original, local, deadline)
            return
        _queue_lyrics(folder, sid, title, artist, duration, original, local)
    _start_thread(_retry, delay=20)

def _build_lyrics(folder, sid, title, artist, duration, original, local):
    with LYRICS_LOCK:
        # Skipped songs queued behind the lock must not starve the song
        # actually playing: drop if no longer current/queued/processing.
        def _relevant():
            # NOT _keep_ids(): it includes _lyrics_inflight, i.e. this job
            # itself, so every skipped song looked relevant forever.
            with LOCK:
                if sid == (STATE.get("song") or {}).get("id"): return True
                if sid == STATE.get("_processing_key"): return True
                return any(sid == yt_id(q.get("url") or "") or
                           (q.get("local_file") and sid == local_sid(
                               DATA / "inbox" / Path(str(q["local_file"])).name))
                           for q in STATE["queue"])
        if not _relevant():
            return
        try:
            lyrics_file = folder / "lyrics.json"
            if lyrics_file.exists() and valid_lyrics_file(lyrics_file, allow_none=True): return
            lines, source = [], "none"
            rec = None if local else fetch_lrclib(
                title, artist, duration, cancel_check=lambda: not _relevant())
            if rec and rec.get("syncedLyrics"):
                lines, source = parse_lrc(rec["syncedLyrics"]), "lrclib-synced"
            elif rec and rec.get("plainLyrics"):
                lines = [{"time": None, "text": t.strip()[:500]}
                         for t in rec["plainLyrics"].splitlines() if t.strip()]
                source = "lrclib-plain"
            if not lines and folder.is_dir():
                vtts = sorted(folder.glob("*.vtt"),
                              key=lambda p: (0 if re.search(r'\.(en|hi|es)\.vtt$', p.name) else 1, p.name))
                for v in vtts:
                    try: lines = parse_vtt(v)
                    except Exception: lines = []
                    if lines: source = "youtube-transcript"; break
            transient = False
            if not lines and _groq_key():
                # Cloud Whisper: no CPU/RAM fight with stripping, so no
                # deferral. Failure falls through to local Whisper.
                lines = groq_whisper_lines(
                    original, duration, title, artist,
                    cancel_check=lambda: not _relevant())
                if lines:
                    source = "groq-whisper"
            if not lines and (STATE["deps"].get("faster_whisper") or STATE["deps"].get("whisper")):
                dur = duration or probe_duration(original)
                if not dur:
                    # Unknown length (probe failed / no ffprobe): Whisper on
                    # a multi-hour upload would hold LYRICS_LOCK and RAM for
                    # hours with no timeout. The none record's TTL lets a
                    # later replay retry once the file can be probed.
                    log("lyrics: skipping Whisper, unknown duration for", sid)
                elif dur > WHISPER_MAX_S:
                    log("lyrics: skipping Whisper for %.0fs song %s" % (dur, sid))
                elif _STRIPPING or free_ram_mb() < 1000:
                    # Whisper vs stripper contention: both are CPU+RAM
                    # heavy on the N100/Pi, and running them together
                    # slowed the strip (the thing playback is waiting
                    # for) and risked OOM. LRCLIB/VTT above are cheap
                    # and already tried; only the Whisper fallback
                    # defers. Transient: no none record, background
                    # retry once stripping finishes. The lyrics hold
                    # releases on builder exit, so progressive playback
                    # is not held hostage to a deferred Whisper.
                    log("lyrics: deferring Whisper (%s) for %s"
                        % ("strip running" if _STRIPPING else "low RAM", sid))
                    transient = True
                    with LOCK:
                        if sid == (STATE.get("song") or {}).get("id") \
                                and STATE.get("waiting_lyrics"):
                            STATE["_wait_release_message"] = (
                                "Lyrics still building — playing without "
                                "them for now.")
                    _schedule_lyrics_retry(folder, sid, title, artist,
                                           duration, original, local)
                else:
                    lines, source = whisper_lines(
                        original, cancel_check=lambda: not _relevant(),
                        lang=detect_lyrics_language(title, artist)), "whisper"
                    if not lines:
                        source = "none"
            lines = lines[:600]  # a real song is nowhere near this; a hostile
            # LRCLIB/VTT payload with 100k lines would freeze the TV renderer
            try: lines = enrich_lyrics(lines, cancel_check=lambda: not _relevant())
            except Exception: pass
            if not lines and not _relevant():
                transient = True  # skipped: do not poison replay with none
            if folder.is_dir() and (lines or not transient):
                payload = _dumps(
                    {"source": source, "synced": any(l.get("time") is not None for l in lines),
                     "lines": lines, "fetched_at": time.time(),
                     "lyrics_v": 5, "groq_tried": bool(_groq_key())})
                if len(payload.encode("utf-8")) > 1900000:
                    # Oversize lyrics would 404 forever and rebuild every
                    # play: strip enrichment, then truncate lines.
                    for l in lines:
                        l["transliteration"] = ""; l["translation"] = ""
                    payload = _dumps({"source": source, "synced": any(
                        l.get("time") is not None for l in lines),
                        "lines": lines[:300], "fetched_at": time.time(),
                        "lyrics_v": 5, "groq_tried": bool(_groq_key())})
                atomic_write(lyrics_file, payload)
                log("lyrics ready", sid, source, len(lines))
        except Exception as e:
            log("lyrics build failed", sid, e)

_local_sid_cache = {}
def local_sid(src):
    try:
        st = src.stat(); key = (str(src), st.st_size, st.st_mtime_ns)
        if key in _local_sid_cache: return _local_sid_cache[key]
    except Exception:
        key = None
    """Stem alone collided: song.mp3 and a different song.wav (or a re-upload
    of a fixed file) shared a folder and the first file played forever."""
    h = hashlib.sha256()
    try:
        with open(src, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk: break
                h.update(chunk)
    except Exception:
        pass
    stem = re.sub(r'[^A-Za-z0-9]+', '-', src.stem).strip('-')[:32] or "song"
    sid = "local-%s-%s" % (stem, h.hexdigest()[:16])
    if key:
        if len(_local_sid_cache) > 256: _local_sid_cache.clear()
        _local_sid_cache[key] = sid
    return sid

def _demucs_stamp(original):
    try:
        st = original.stat()
        # Include MDX strip stamp: changing model/step/compensate must
        # allow a retry, and the marker now also gates the MDX path (a
        # full-pipeline failure must not be retried on every replay,
        # especially now playback holds waiting for the strip).
        return {"size": st.st_size, "mtime_ns": st.st_mtime_ns,
                "model": os.environ.get("DEMUCS_MODEL") or "htdemucs",
                "strip": _strip_stamp()}
    except Exception:
        return {}

def _demucs_recently_failed(folder, original):
    """Deterministic Demucs failure must not re-run for up to the timeout
    on every replay. Marker keyed by original stamp+model, 24h TTL."""
    try:
        rec = _read_json(folder / "instrumental.failed.json", {})
        return (isinstance(rec, dict)
                and rec.get("stamp") == _demucs_stamp(original)
                and time.time() - float(rec.get("at") or 0) < 86400)
    except Exception:
        return False

def _demucs_mark_failed(folder, original):
    try:
        atomic_write(folder / "instrumental.failed.json",
                     _dumps({"stamp": _demucs_stamp(original), "at": time.time()}))
    except Exception:
        pass

def require_disk(min_mb, what):
    try:
        free = shutil.disk_usage(DATA).free
    except Exception:
        return
    if free < min_mb * 1024 * 1024:
        raise RuntimeError("Server disk is nearly full (%dMB free), so %s was stopped. "
                           "Free some space / clear old cached songs, then retry."
                           % (free // (1024 * 1024), what))

def _read_info_meta(folder):
    return _read_json(folder / "original.info.json", {})

def _start_thread(target, args=(), delay=None):
    """Start a daemon thread/Timer, returning False instead of raising.
    Thread creation can fail under resource pressure; the old code let that
    exception escape after STATE was already set to 'processing' with the
    queue popped, wedging playback until a manual Play/Next."""
    try:
        t = (threading.Timer(delay, target, args=args) if delay is not None
             else threading.Thread(target=target, args=args, daemon=True))
        t.daemon = True
        t.start()
        return True
    except Exception as e:
        log("could not start thread:", e)
        return False

def _instrumental_file(folder):
    for name in ("instrumental.mp3", "instrumental.wav"):
        f = folder / name
        try:
            if f.is_file() and f.stat().st_size >= 2000:
                return f
        except OSError:
            pass
    return None

def _mdx_model():
    # KARA is the fast local fallback (~1.5x realtime on the N100) but
    # keeps backing vocals by design, so lyrics stayed audible (user
    # test 2026-12-25). Inst_HQ_3 removes lead+backing but benchmarked
    # 156s per 20s clip locally -- unusable; it stays available via
    # LA_DISCOTECA_MDX_MODEL for quality-over-speed. The Music.AI API
    # (below) is the quality+speed path when a key is configured.
    for cand in [os.environ.get("LA_DISCOTECA_MDX_MODEL"),
                 str(ROOT.parent / "models" / "UVR_MDXNET_KARA.onnx"),
                 str(Path.home() / ".local/share/la-discoteca/UVR_MDXNET_KARA.onnx"),
                 # 9662 removes backing too but measured 73s/20s clip on
                 # N100 (3.7x realtime) vs KARA ~1x: env-select only.
                 str(ROOT.parent / "models" / "UVR_MDXNET_3_9662.onnx"),
                 str(ROOT.parent / "models" / "UVR-MDX-NET-Inst_HQ_3.onnx"),
                 str(Path.home() / ".local/share/la-discoteca/UVR-MDX-NET-Inst_HQ_3.onnx")]:
        if cand and Path(cand).is_file():
            return Path(cand)
    return None

STRIP_STAMP_VERSION = 4  # bump when stripper params/model handling change

def _strip_stamp():
    model = _mdx_model()
    try:
        m = model.stat() if model else None
        sig = [model.name, m.st_size, int(m.st_mtime)] if m else None
    except OSError:
        sig = None
    return {"v": STRIP_STAMP_VERSION, "model": sig,
            "api": bool(os.environ.get("MUSIC_AI_API_KEY", "").strip()
                        or os.environ.get("STEMSPLIT_API_KEY", "").strip()
                        or os.environ.get("MVSEP_API_KEY", "").strip()),
            "step": os.environ.get("DISCOTECA_STRIP_STEP", "248"),
            "compensate": os.environ.get("DISCOTECA_STRIP_COMPENSATE", "")}

def _write_strip_stamp(folder):
    try: atomic_write(folder / "instrumental.stamp.json", _dumps(_strip_stamp()))
    except Exception: pass

def _instrumental_current(folder):
    """Cached instrumental only if made by current stripper/model/params.
    Missing stamp = pre-stamp cache: re-strip once so fixes reach it."""
    f = _instrumental_file(folder)
    if f is None:
        return None
    # Capped read: a corrupt multi-GB stamp must not OOM every replay.
    rec = _read_json(folder / "instrumental.stamp.json", {})
    return f if rec == _strip_stamp() else None

def _mdx_available():
    return _mdx_model() is not None and bool(shutil.which("ffmpeg"))


def _mdx_profile_env(model):
    """Rust stripper params for the model (python stripper profiles itself)."""
    name = (model.name if model else "").lower()
    if "9662" in name:
        return {"MDX_NFFT": "6144", "MDX_DIMF": "2048",
                "DISCOTECA_STRIP_DIRECT": "0",
                "DISCOTECA_STRIP_COMPENSATE":
                    os.environ.get("DISCOTECA_STRIP_COMPENSATE", "1.035")}
    if "inst_hq_3" in name:
        return {"MDX_NFFT": "6144", "MDX_DIMF": "3072",
                "DISCOTECA_STRIP_DIRECT": "1",
                "DISCOTECA_STRIP_COMPENSATE":
                    os.environ.get("DISCOTECA_STRIP_COMPENSATE", "1.022")}
    return {"MDX_NFFT": "4096", "MDX_DIMF": "2048",
            "DISCOTECA_STRIP_DIRECT": "0",
            "DISCOTECA_STRIP_COMPENSATE":
                os.environ.get("DISCOTECA_STRIP_COMPENSATE", "1.05")}

def strip_vocals_mdx(folder, original, duration, cancel_check=None, progress=None,
                     out_name="instrumental.mp3", write_stamp=True, no_peak=False):
    """Rust MDX-Net KARA stripper (~realtime on N100, benchmarked 20.5s/20s
    vs Demucs 168s/20s). Falls back to Python ONNX, then Demucs.
    out_name/write_stamp: progressive segment strips write segment files
    that must not be stamped as the full instrumental."""
    model = _mdx_model()
    # Whole-song spectrogram buffers: >15min risks OOM on 4-8GB machines.
    if not model or not shutil.which("ffmpeg") or (duration or 0) > 900:
        return False
    target = folder / out_name
    tmp = folder / "instrumental.tmp.mp3"
    rust = shutil.which("discoteca-strip") or str(Path.home() / ".apps/discoteca-strip")
    # MDX is ~realtime; a hung stripper must not hold STRIP_LOCK for the
    # 30-min Demucs timeout. 3x duration + slack, capped by that timeout.
    mdx_timeout = min(DEMUCS_TIMEOUT_S, max(180, int((duration or 180) * 3) + 120))
    started = mono(); expected = max(15.0, (duration or 180) * 1.05)
    stop_evt = threading.Event()
    def _tick():
        while not stop_evt.wait(3):
            if progress:
                try: progress(min(95, int((mono()-started)/expected*100)))
                except Exception: pass
    threading.Thread(target=_tick, daemon=True).start()
    # Engine choice by RAM, measured on the Chromebook with a 30s clip:
    # Rust 22.9s / 1219MB peak RSS; Python ONNX (arena+pattern off, see
    # mdx_strip.py) 32.0s / 1098MB. Below DEMUCS_MIN_FREE_MB the lower-RSS
    # Python path is the reliable one and needs no Rust rebuild to deploy;
    # above it Rust is faster. DISCOTECA_STRIP_ENGINE=rust|python forces.
    engine = (os.environ.get("DISCOTECA_STRIP_ENGINE") or "auto").lower()
    rust_ok = Path(rust).is_file() and os.access(rust, os.X_OK)
    python_ok = _module("onnxruntime") and _module("numpy")
    use_rust = rust_ok and (engine == "rust" or not python_ok
                            or (engine != "python"
                                and free_ram_mb() >= DEMUCS_MIN_FREE_MB))
    if rust_ok and python_ok and not use_rust:
        log("low RAM (%dMB): using Python MDX (lower RSS)" % free_ram_mb())
    r = None
    try:
        if use_rust:
            raw_in, raw_out = folder/"mdx_in.raw", folder/"mdx_out.raw"
            try:
                r = run(["ffmpeg","-y","-v","error","-i",str(original),"-f","f32le",
                         "-ac","2","-ar","44100",str(raw_in)], timeout=120, cancel_check=cancel_check)
                if r.returncode == 0:
                    r = run(["sh","-c", "%s %s < %s > %s" % (
                                shlex.quote(rust), shlex.quote(str(model)),
                                shlex.quote(str(raw_in)), shlex.quote(str(raw_out)))],
                            timeout=mdx_timeout, cancel_check=cancel_check,
                            env_extra={**_mdx_profile_env(model),
                                       **({"DISCOTECA_STRIP_NO_PEAK": "1"}
                                          if no_peak else {})})
                if r.returncode == 0:
                    r = run(["ffmpeg","-y","-v","error","-f","f32le","-ac","2","-ar","44100",
                             "-i",str(raw_out),"-codec:a","libmp3lame","-b:a","192k",str(tmp)],
                            timeout=180, cancel_check=cancel_check)
            finally:
                raw_in.unlink(missing_ok=True); raw_out.unlink(missing_ok=True)
            if r is not None and r.returncode != 0 and not (cancel_check and cancel_check()):
                log("rust stripper failed, trying python MDX:", (r.stderr or "")[-200:])
                r = None
        if r is None and not (cancel_check and cancel_check()):
            # Rust missing/broken must not mean Demucs-or-nothing.
            r = run([sys.executable, str(ROOT/"mdx_strip.py"), str(original),
                     str(model), str(tmp)], timeout=mdx_timeout,
                    cancel_check=cancel_check,
                    env_extra={"DISCOTECA_STRIP_NO_PEAK": "1"} if no_peak else None)
    finally:
        stop_evt.set()
    if r is not None and r.returncode == 0 and valid_audio(tmp) and (not duration or not ffprobe_available()
            or duration_close(probed_duration_cached(tmp), duration)):
        tmp.replace(target); Path(str(tmp)+".ok").unlink(missing_ok=True)
        if write_stamp:
            _write_strip_stamp(folder)
            (folder/"instrumental.failed.json").unlink(missing_ok=True)
        if progress:
            try: progress(100)
            except Exception: pass
        return True
    tmp.unlink(missing_ok=True)
    log("mdx strip failed, falling back to Demucs:", ((r.stderr or "")[-200:] if r else "cancelled"))
    return False

def _publish_partial(sid, instance, ready_until, seg, threshold):
    """A stripped segment landed and an immutable full-duration prog
    file (stripped prefix + original tail) was built for it. Record the
    frontier; load the prog file only when playback is held waiting for
    the progressive start (frontier past threshold, so a slower-than-
    realtime stripper stays ahead of playback) or the loaded prog's
    stripped boundary is near. Loading every segment would hiccup the
    TV for no benefit while playback is inside the stripped prefix."""
    with LOCK:
        song = STATE.get("song") or {}
        if song.get("id") != sid or song.get("instance") != instance \
                or STATE["status"] not in ("playing", "paused"):
            return
        pos = now_pos() if STATE["playing"] else STATE["position"]
        loaded_until = _clamp_duration(song.get("partial_until"))
        song = dict(song)
        song["partial_ready_until"] = round(ready_until, 2)
        song["partial_ready_seg"] = seg
        song["strip_threshold"] = round(threshold, 2)
        want_start = bool(STATE.get("waiting_strip")) \
            and ready_until >= threshold and seg is not None
        near_boundary = bool(loaded_until) and pos >= loaded_until - 12
        underrun = bool(loaded_until) and pos >= loaded_until
        # First swap from the original when the hold is NOT in force:
        # user Resume/Pause override (or strip-wait timeout) during the
        # hold used to leave every prog splice built-but-never-loaded,
        # so vocals played until the final instrumental landed -- and
        # _should_splice rebuilt a whole-song splice every segment for
        # nothing. Not while waiting_strip: loading a prog sets
        # partial_until, which the waiter treats as strip-ready and
        # would release the hold before the threshold. Frontier must
        # be ahead of the playhead, else the swap buys nothing yet.
        first_swap = not loaded_until and not STATE.get("waiting_strip") \
            and seg is not None and ready_until > pos
        if seg is not None and (want_start or near_boundary or underrun
                                or first_swap) \
                and ready_until > loaded_until:
            song["karaoke"] = True
            song["partial_until"] = round(ready_until, 2)
            song["partial_seg"] = seg
            # Distinct URL per prog: TV dedupes loads by audio_url, so
            # reusing the pending-strip URL would keep the original.
            song["audio_url"] = ("/audio/" + sid
                                 + "?mode=prog&seg=%d&v=%d" % (seg, instance))
            song["start_pos"] = round(pos, 2)
            STATE["song"] = song
            STATE["position"] = pos; STATE["position_at"] = mono()
            set_command("load", song)
        else:
            STATE["song"] = song
        if want_start and STATE.get("waiting_strip"):
            STATE["waiting_strip"] = False
            STATE["_strip_wait_deadline"] = 0.0
            if not STATE.get("waiting_lyrics"):
                STATE["_wait_instance"] = None
                if STATE["status"] == "paused":
                    STATE["status"] = "playing"; STATE["playing"] = True
                    STATE["position_at"] = mono()
                    STATE["_pos_frozen"] = _tv_stale()
                    STATE["_song_started_mono"] = mono()
                    if (STATE.get("message") or "").startswith(
                            ("Waiting", "Stripping")):
                        STATE["message"] = STATE.get(
                            "_wait_release_message") or ""
                    STATE["_wait_release_message"] = ""
            else:
                STATE["message"] = _wait_message_locked()
        log("karaoke frontier %.0fs (threshold %.0fs)" % (ready_until, threshold), sid)

def _concat_mp3(parts, target, cancel_check=None):
    """Concat mp3 segments with re-encode. Stream copy produced a prog
    file whose duration metadata summed segment headers (214s for a
    199s song on the Chromebook), breaking TV duration/ended; decode+
    encode is ~2s and sample-accurate enough at segment joins."""
    lst = target.with_name(target.name + ".list.txt")
    try:
        lst.write_text("".join("file '%s'\n" % str(p).replace("'", "'\\''")
                               for p in parts), encoding="utf-8")
        tmp = target.with_name(target.name + ".tmp.mp3")
        r = run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                 "-i", str(lst), "-codec:a", "libmp3lame", "-b:a", "192k",
                 str(tmp)],
                timeout=180, cancel_check=cancel_check)
        if r.returncode == 0 and valid_audio(tmp):
            tmp.replace(target)
            Path(str(tmp) + ".ok").unlink(missing_ok=True)
            return True
        tmp.unlink(missing_ok=True)
        return False
    finally:
        lst.unlink(missing_ok=True)


def _should_splice(sid, instance, ready_until, threshold):
    """Building a prog splice re-encodes the whole song (~seconds), so
    only build one when a load is actually due: progressive start,
    near the loaded frontier, or first swap from the original."""
    with LOCK:
        song = STATE.get("song") or {}
        if song.get("id") != sid or song.get("instance") != instance \
                or STATE["status"] not in ("playing", "paused"):
            return False
        if STATE.get("waiting_strip"):
            return ready_until >= threshold
        loaded_until = _clamp_duration(song.get("partial_until"))
        pos = now_pos() if STATE["playing"] else STATE["position"]
        if not loaded_until:
            # Resume-override: swap original -> prog, but only once the
            # frontier is ahead of the playhead; building a splice the
            # publish step will not load just steals CPU from stripping.
            return ready_until > pos
        return pos >= loaded_until - 25

def _splice_prog(parts, original, ready_until, target, cancel_check=None):
    """Stripped prefix + original tail in ONE encode via filter concat
    (tail trimmed in-filter; no separate tail file/encode)."""
    inputs = []
    for part in parts:
        inputs += ["-i", str(part)]
    inputs += ["-i", str(original)]
    n = len(parts)
    filt = ("[%d:a]atrim=start=%.3f,asetpts=PTS-STARTPTS[tail];" % (n, ready_until)
            + "".join("[%d:a]" % i for i in range(n))
            + "[tail]concat=n=%d:v=0:a=1[out]" % (n + 1))
    tmp = target.with_name(target.name + ".tmp.mp3")
    r = run(["ffmpeg", "-y", "-v", "error"] + inputs
            + ["-filter_complex", filt, "-map", "[out]",
               "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)],
            timeout=180, cancel_check=cancel_check)
    if r.returncode == 0 and valid_audio(tmp):
        tmp.replace(target)
        Path(str(tmp) + ".ok").unlink(missing_ok=True)
        return True
    tmp.unlink(missing_ok=True)
    return False



# --- MVSep cloud stripper (FREE primary) ------------------------------
# Free registered account: 50 separations/day, <=10min/100MB per file,
# 1 concurrent, limited API (mvsep.com plans, checked 2026-12-25).
# That is ~50 songs/day free forever, vs StemSplit 5 free minutes total.
# BS Roformer sep_type 40 (SDR instrum 18.20 default) removes lead AND
# backing vocals. Songs >9min are chunked into <=9min pieces (each
# counts as one separation) and rejoined, so hour-long songs work.
# Key ONLY from MVSEP_API_KEY in ~/.config/la-discoteca.env (mvsep.com
# sign up > API page), never chat/logged. Failure -> next provider/local.

def _mvsep_key():
    return os.environ.get("MVSEP_API_KEY", "").strip()

def _mvsep_status(info):
    """Job status string from a GET-result payload (shape varies)."""
    if isinstance(info, dict):
        for k in ("status", "state"):
            if isinstance(info.get(k), str):
                return info[k].strip().lower()
        data = info.get("data")
        if isinstance(data, dict):
            return _mvsep_status(data)
    return ""

def _mvsep_shape(o, depth=0):
    """Sanitised result shape for debug logs: keys/types/status and
    file type/name hints only -- never URLs, hashes of files, or keys."""
    if depth > 4:
        return "..."
    if isinstance(o, dict):
        out = {}
        for k, v in list(o.items())[:20]:
            lk = str(k).lower()
            if lk in ("status", "state", "success", "type", "stem",
                      "name", "filename", "file_name", "message",
                      "queue_count", "current_order", "eta_seconds",
                      "position", "progress"):
                out[k] = str(v)[:80]
            elif isinstance(v, (dict, list)):
                out[k] = _mvsep_shape(v, depth + 1)
            elif isinstance(v, str) and v.startswith("http"):
                out[k] = "<url>"
            else:
                out[k] = type(v).__name__
        return out
    if isinstance(o, list):
        return [_mvsep_shape(v, depth + 1) for v in o[:6]]
    return type(o).__name__

def _mvsep_find_instrum(info):
    """Instrumental URL from a result payload, or None. Sibling fields
    (type/name/filename next to a url/link) count as hints: result URLs
    are often opaque, which previously left us polling a finished job
    forever because neither the key nor the URL said 'instrum'."""
    found = []
    def walk(o, hint=""):
        if isinstance(o, dict):
            sib = " ".join(str(v) for k, v in o.items()
                           if str(k).lower() in ("type", "stem", "name",
                                                 "filename", "file_name")
                           and isinstance(v, str))
            for k, v in o.items():
                walk(v, (hint + " " + sib + " " + str(k)).lower())
        elif isinstance(o, list):
            for v in o:
                walk(v, hint)
        elif isinstance(o, str) and o.startswith("http"):
            found.append((hint, o))
    walk(info)
    for hint, u in found:
        low = hint + " " + u.lower()
        # sep_type 40 returns files typed "Vocals" and "Other"
        # (Other = instrumental, verified live 2026-12-25).
        if "input" in low:
            continue
        if any(w in low for w in ("instrum", "accompan", "no_vocal",
                                  "no-vocal", " other")) \
                and "vocal" not in low.replace("no_vocal", "") \
                .replace("no-vocal", ""):
            return u
    return None

def _mvsep_one(folder, src, duration, cancel_check, progress, frac0, frac1):
    """One MVSep separation; returns instrumental Path or raises.
    Cloud wait budget (MVSEP_TIMEOUT_S, default 600s incl. queue):
    user chose cloud-only, so we wait out the queue (logging
    queue_count/current_order/eta_seconds) rather than falling back
    to local stripping."""
    key = _mvsep_key()
    sep_type = os.environ.get("MVSEP_SEP_TYPE", "40").strip() or "40"
    try:
        budget = float(os.environ.get("MVSEP_TIMEOUT_S", "600"))
    except ValueError:
        budget = 600.0
    budget = max(30.0, min(1800.0, budget))
    started = mono()
    deadline = started + budget
    last_pct = [int(frac0)]
    phase_at = {}
    def report(status, eta=None):
        # Real progress by phase: queue ETA while waiting, elapsed
        # processing time (typical ~70s) while processing. Monotonic.
        now = mono()
        phase_at.setdefault(status, now)
        if status in ("waiting", "queued"):
            base = 8
            if eta:
                base = max(8, min(30, int(30 - eta / 20)))
            pct_phase = base
        elif status == "processing":
            pct_phase = min(88, 32 + int((now - phase_at[status]) / 70 * 56))
        elif status in ("distributing", "merging"):
            pct_phase = 92
        elif status in ("done", "finished", "completed", "success"):
            pct_phase = 97
        else:
            pct_phase = min(60, 10 + int((now - started) / 10))
        pct = int(frac0 + (frac1 - frac0) * pct_phase / 100)
        if progress and pct > last_pct[0]:
            last_pct[0] = pct
            try: progress(pct)
            except Exception: pass
    boundary = "----discoteca" + hashlib.sha256(os.urandom(16)).hexdigest()
    fields = {"api_token": key, "sep_type": sep_type, "output_format": "0"}
    if os.environ.get("MVSEP_ADD_OPT1", "").strip():
        fields["add_opt1"] = os.environ["MVSEP_ADD_OPT1"].strip()
    body = b""
    for k, v in fields.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\""
                 "\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
    data = Path(src).read_bytes()
    body += ("--%s\r\nContent-Disposition: form-data; name=\"audiofile\"; "
             "filename=\"%s\"\r\nContent-Type: audio/mpeg\r\n\r\n"
             % (boundary, Path(src).name)).encode() + data
    body += ("\r\n--%s--\r\n" % boundary).encode()
    log("mvsep: uploading %.1fMB sep_type=%s budget=%.0fs"
        % (len(data) / 1e6, sep_type, budget), folder.name)
    req = urllib.request.Request(
        "https://www.mvsep.com/api/separation/create", data=body,
        method="POST", headers={
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "User-Agent": "LaDiscoteca"})
    with urllib.request.urlopen(
            req, timeout=max(10, deadline - mono())) as r:
        created = json.loads(r.read().decode("utf-8", "replace") or "{}")
    if not created.get("success"):
        log("mvsep: create rejected shape=%s" % _mvsep_shape(created),
            folder.name)
        raise RuntimeError("mvsep create failed: %s"
                           % str((created.get("data") or {}).get("message"))[:160])
    cdata = created.get("data") or {}
    link = cdata.get("link")
    job_hash = cdata.get("hash") or (str(link).rstrip("/").rsplit("/", 1)[-1]
                                     if link else "?")
    if not link:
        log("mvsep: create ok but no link shape=%s" % _mvsep_shape(created),
            folder.name)
        raise RuntimeError("mvsep create: no result link")
    if link.startswith("/"):
        link = "https://www.mvsep.com" + link
    log("mvsep: job hash=%s created in %.0fs, polling (budget %.0fs)"
        % (job_hash, mono() - started, budget), folder.name)
    url = None
    last_status = None
    last_log = 0.0
    while mono() < deadline:
        if cancel_check and cancel_check():
            raise RuntimeError("cancelled")
        report(last_status or "waiting")
        time.sleep(2)
        req = urllib.request.Request(link, headers={"User-Agent": "LaDiscoteca"})
        with urllib.request.urlopen(
                req, timeout=max(5, min(15, deadline - mono()))) as r:
            info = json.loads(r.read().decode("utf-8", "replace") or "{}")
        status = _mvsep_status(info)
        _d = info.get("data") if isinstance(info, dict) else None
        eta = _d.get("eta_seconds") if isinstance(_d, dict) else None
        url = _mvsep_find_instrum(info)
        now = mono()
        if status != last_status or now - last_log >= 15:
            log("mvsep: hash=%s status=%s elapsed=%.0fs shape=%s"
                % (job_hash, status or "?", now - started,
                   _mvsep_shape(info)), folder.name)
            last_status, last_log = status, now
        report(status, eta if isinstance(eta, (int, float)) else None)
        if url:
            break
        if status in ("failed", "error", "cancelled", "canceled"):
            raise RuntimeError("mvsep job %s (hash=%s)" % (status, job_hash))
        if status in ("done", "finished", "completed", "success"):
            # Finished but nothing recognisable: fail NOW with the
            # shape logged, don't poll a done job until the deadline.
            log("mvsep: hash=%s DONE but no instrumental found shape=%s"
                % (job_hash, _mvsep_shape(info)), folder.name)
            raise RuntimeError("mvsep done, no instrumental in result")
    if not url:
        raise RuntimeError(
            "mvsep timed out after %.0fs (hash=%s last status=%s); "
            "cloud-only, no local fallback" % (budget, job_hash, last_status or "?"))
    log("mvsep: hash=%s instrumental ready in %.0fs, downloading"
        % (job_hash, mono() - started), folder.name)
    raw = folder / ("mvsep_%s.raw" % hashlib.sha256(url.encode()).hexdigest()[:8])
    req = urllib.request.Request(url, headers={"User-Agent": "LaDiscoteca"})
    with urllib.request.urlopen(req, timeout=60) as r, open(raw, "wb") as f:
        shutil.copyfileobj(r, f, 1024 * 256)
    return raw

def strip_vocals_mvsep(folder, original, duration, cancel_check=None,
                       progress=None):
    key = _mvsep_key()
    if not key or ("mvsep:" + str(folder)) in _API_FAILED:
        return False
    started = mono()
    chunks = []
    try:
        if progress:
            try: progress(5)
            except Exception: pass
        dur = duration or probed_duration_cached(original) or 180
        if dur <= 540:
            parts = [(Path(original), dur)]
        else:
            # Free tier caps files at 10 min: split, separate, rejoin.
            n = int(dur // 540) + 1
            parts = []
            for i in range(n):
                seg = folder / ("mvsep_chunk_%d.mp3" % i)
                r = run(["ffmpeg", "-y", "-v", "error", "-ss", str(i * 540),
                         "-t", "540", "-i", str(original),
                         "-codec:a", "libmp3lame", "-b:a", "192k", str(seg)],
                        timeout=300, cancel_check=cancel_check)
                if r.returncode != 0 or not valid_audio(seg):
                    raise RuntimeError("mvsep chunk split failed")
                chunks.append(seg)
                parts.append((seg, min(540, dur - i * 540)))
            log("mvsep: %d chunks for %.0fs song" % (n, dur), folder.name)
        raws = []
        for i, (src, d) in enumerate(parts):
            raw = _mvsep_one(folder, src, d, cancel_check, progress,
                             5 + 85 * i / len(parts),
                             5 + 85 * (i + 1) / len(parts))
            raws.append(raw); chunks.append(raw)
            log("mvsep chunk %d/%d done" % (i + 1, len(parts)), folder.name)
        tmp = folder / "instrumental.tmp.mp3"
        if len(raws) == 1:
            enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(raws[0]),
                       "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)],
                      timeout=180, cancel_check=cancel_check)
        else:
            lst = folder / "mvsep_concat.txt"
            lst.write_text("".join("file '%s'\n" % r.name for r in raws))
            chunks.append(lst)
            enc = run(["ffmpeg", "-y", "-v", "error", "-f", "concat",
                       "-safe", "0", "-i", str(lst),
                       "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)],
                      timeout=300, cancel_check=cancel_check)
        if enc.returncode != 0 or not valid_audio(tmp) or (
                duration and ffprobe_available()
                and not duration_close(probed_duration_cached(tmp), duration)):
            tmp.unlink(missing_ok=True)
            raise RuntimeError("mvsep download invalid")
        tmp.replace(folder / "instrumental.mp3")
        Path(str(tmp) + ".ok").unlink(missing_ok=True)
        _write_strip_stamp(folder)
        (folder / "instrumental.failed.json").unlink(missing_ok=True)
        log("mvsep strip done in %.0fs" % (mono() - started), folder.name)
        if progress:
            try: progress(100)
            except Exception: pass
        return True
    except Exception as e:
        log("mvsep strip failed, falling back:", str(e)[:200])
        _API_FAILED.add("mvsep:" + str(folder))
        return False
    finally:
        for c in chunks:
            try: Path(c).unlink(missing_ok=True)
            except Exception: pass


# --- StemSplit cloud stripper (primary: fastest benchmarked) ----------
# HTDemucs FT on GPU; independent benchmark 2026: ~42s end-to-end for a
# 4-min song vs LALAL.AI 58s / Moises 75s. 5 free minutes on signup,
# then pay-as-you-go credits (1 credit = 1s audio; $2/10min-$30/300min
# at stemsplit.io/pricing, checked 2026-12-25). Key ONLY from
# STEMSPLIT_API_KEY in ~/.config/la-discoteca.env, never chat/logged.
# Quality: STEMSPLIT_QUALITY=FAST|BALANCED|BEST (default BALANCED:
# user wants quick, but not at KARA-style audible-lyrics quality).

def _stemsplit_key():
    return os.environ.get("STEMSPLIT_API_KEY", "").strip()

def _ss_req(method, url, key, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + key,
        **({"Content-Type": "application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")

def strip_vocals_stemsplit(folder, original, duration, cancel_check=None,
                           progress=None):
    key = _stemsplit_key()
    if not key or ("stemsplit:" + str(folder)) in _API_FAILED:
        return False
    base = "https://stemsplit.io/api/v1"
    started = mono()
    try:
        if progress:
            try: progress(5)
            except Exception: pass
        up = _ss_req("POST", base + "/upload", key,
                     {"filename": Path(original).name})
        data = Path(original).read_bytes()
        req = urllib.request.Request(up["uploadUrl"], data=data,
                                     method="PUT",
                                     headers={"Content-Type": "audio/mpeg"})
        with urllib.request.urlopen(req, timeout=300) as r:
            r.read()
        if cancel_check and cancel_check():
            return False
        quality = (os.environ.get("STEMSPLIT_QUALITY") or "BALANCED").upper()
        if quality not in ("FAST", "BALANCED", "BEST"):
            quality = "BALANCED"
        job = _ss_req("POST", base + "/jobs", key, {
            "uploadKey": up["uploadKey"], "outputType": "INSTRUMENTAL",
            "quality": quality, "outputFormat": "MP3"})
        job_id = job["id"]
        log("stemsplit job started", job_id, quality)
        deadline = mono() + max(300, int((duration or 180) * 2) + 180)
        url = None
        while mono() < deadline:
            if cancel_check and cancel_check():
                return False
            time.sleep(2)  # poll tight: user wants quick start
            info = _ss_req("GET", base + "/jobs/" + job_id, key)
            if progress and isinstance(info.get("progress"), (int, float)):
                try: progress(min(95, 5 + int(info["progress"] * 0.9)))
                except Exception: pass
            status = (info.get("status") or "").upper()
            if status == "COMPLETED":
                out = (info.get("outputs") or {}).get("instrumental") or {}
                url = out.get("url") if isinstance(out, dict) else out
                break
            if status in ("FAILED", "ERROR"):
                raise RuntimeError("stemsplit job failed: %s"
                                   % str(info.get("errorMessage"))[:120])
        if not url:
            raise RuntimeError("stemsplit job timed out / no instrumental")
        raw = folder / "api_instrumental.raw"
        req = urllib.request.Request(url, headers={"User-Agent": "LaDiscoteca"})
        with urllib.request.urlopen(req, timeout=300) as r, \
                open(raw, "wb") as f:
            shutil.copyfileobj(r, f, 1024 * 256)
        tmp = folder / "instrumental.tmp.mp3"
        enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(raw),
                   "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)],
                  timeout=180, cancel_check=cancel_check)
        raw.unlink(missing_ok=True)
        if enc.returncode != 0 or not valid_audio(tmp) or (
                duration and ffprobe_available()
                and not duration_close(probed_duration_cached(tmp), duration)):
            tmp.unlink(missing_ok=True)
            raise RuntimeError("stemsplit download invalid")
        tmp.replace(folder / "instrumental.mp3")
        Path(str(tmp) + ".ok").unlink(missing_ok=True)
        _write_strip_stamp(folder)
        (folder / "instrumental.failed.json").unlink(missing_ok=True)
        log("stemsplit strip done in %.0fs" % (mono() - started), folder.name)
        if progress:
            try: progress(100)
            except Exception: pass
        return True
    except Exception as e:
        log("stemsplit strip failed, falling back:", str(e)[:200])
        _API_FAILED.add("stemsplit:" + str(folder))
        return False


# --- Free.ai cloud stripper (second FREE provider) ---------------------
# 30,000 free tokens/day, ~3,000/song (free.ai, checked 2026-12-25)
# = roughly 10 songs/day free. Mel-Band RoFormer + SCNet.
# Key ONLY from FREEAI_API_KEY in ~/.config/la-discoteca.env (free.ai
# email signup, no card), never chat/logged.
# Verified live 2026-12-25 (Perfect, 264s): POST /v1/audio/separate/
# 404s; POST /v1/music/separate/ (mode=instrumental, model=demucs,
# multipart file) separates SYNCHRONOUSLY (~82s) and returns
# {job_id, stems:{vocals,drums,bass,other,no_vocals,instrumental},
#  tokens, duration_s, share_token, share_url} where stem values are
# RELATIVE paths, not absolute URLs -- resolve against api.free.ai
# (free.ai host as download fallback). Poll paths kept only in case a
# future response returns a job without stems.

def _freeai_key():
    return os.environ.get("FREEAI_API_KEY", "").strip()

def _freeai_candidates(info):
    """Instrumental download URL candidates from a Free.ai payload,
    best first. Stem values may be relative paths (verified live)."""
    vals = []
    def add(v):
        if isinstance(v, str) and v.strip() and v.strip() not in vals:
            vals.append(v.strip())
    def scan(o):
        if not isinstance(o, dict):
            return
        stems = o.get("stems")
        if isinstance(stems, dict):
            for k in ("instrumental", "no_vocals", "no-vocals", "other"):
                add(stems.get(k))
        for k in ("instrumental_url", "instrumental", "no_vocals_url",
                  "audio_url", "download_url", "result_url", "url"):
            add(o.get(k))
        scan(o.get("data"))
    scan(info)
    if not vals:
        u = _mvsep_find_instrum(info)
        if u:
            vals.append(u)
    out = []
    for v in vals:
        if v.startswith("http://") or v.startswith("https://"):
            cands = [v]
        elif v.startswith("/"):
            cands = ["https://api.free.ai" + v, "https://free.ai" + v]
        else:
            cands = ["https://api.free.ai/" + v, "https://free.ai/" + v]
        for c in cands:
            if c not in out:
                out.append(c)
    return out

def strip_vocals_freeai(folder, original, duration, cancel_check=None,
                        progress=None):
    key = _freeai_key()
    if not key or ("freeai:" + str(folder)) in _API_FAILED:
        return False
    started = mono()
    def tick(pct):
        if progress:
            try: progress(int(pct))
            except Exception: pass
    try:
        tick(5)
        boundary = "----discoteca" + hashlib.sha256(os.urandom(16)).hexdigest()
        data = Path(original).read_bytes()
        body = ("--%s\r\nContent-Disposition: form-data; name=\"mode\""
                "\r\n\r\ninstrumental\r\n" % boundary).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"model\""
                 "\r\n\r\ndemucs\r\n" % boundary).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
                 "filename=\"%s\"\r\nContent-Type: audio/mpeg\r\n\r\n"
                 % (boundary, Path(original).name)).encode() + data
        body += ("\r\n--%s--\r\n" % boundary).encode()
        info = None
        last_err = None
        # Separation is synchronous: the POST itself can take ~0.3x the
        # song length, so run it in a thread and tick real progress
        # (and honour cancel) instead of freezing at 5%.
        for path in ("/v1/music/separate/", "/v1/audio/separate/"):
            result = {}
            def _post(path=path, result=result):
                req = urllib.request.Request(
                    "https://api.free.ai" + path, data=body, method="POST",
                    headers={"Authorization": "Bearer " + key,
                             "Content-Type": "multipart/form-data; boundary="
                             + boundary, "User-Agent": "LaDiscoteca"})
                try:
                    with urllib.request.urlopen(req, timeout=900) as r:
                        result["info"] = json.loads(
                            r.read().decode("utf-8", "replace") or "{}")
                except Exception as e:
                    result["err"] = e
            th = threading.Thread(target=_post, daemon=True)
            th.start()
            est = max(30.0, (duration or 240) * 0.35)
            while th.is_alive():
                th.join(2)
                if cancel_check and cancel_check():
                    raise RuntimeError("cancelled")
                tick(min(85, 5 + 80 * (mono() - started) / est))
            if "info" in result:
                info = result["info"]
                log("freeai: POST %s %.0fs tokens=%s shape=%s"
                    % (path, mono() - started,
                       info.get("tokens") if isinstance(info, dict) else "?",
                       _mvsep_shape(info)), folder.name)
                break
            last_err = result.get("err")
            log("freeai: POST %s failed: %s" % (path, str(last_err)[:160]),
                folder.name)
            # A 404 endpoint never created a job: try the next path.
            # Anything else may have spent tokens: do not re-POST.
            if not (isinstance(last_err, urllib.error.HTTPError)
                    and last_err.code == 404):
                break
        if info is None:
            raise RuntimeError("freeai create failed: %s" % last_err)
        deadline = started + 900
        cands = _freeai_candidates(info)
        job = None
        if isinstance(info, dict):
            job = info.get("job_id") or info.get("id") or (
                (info.get("data") or {}).get("job_id")
                if isinstance(info.get("data"), dict) else None)
        while not cands and job and mono() < deadline:
            if cancel_check and cancel_check():
                raise RuntimeError("cancelled")
            time.sleep(3)
            tick(min(90, 85 + int((mono() - started) / 60)))
            for path in ("/v1/audio/jobs/%s/" % job,
                         "/v1/music/separate/%s/" % job,
                         "/v1/audio/separate/%s/" % job,
                         "/v1/jobs/%s/" % job):
                req = urllib.request.Request(
                    "https://api.free.ai" + path,
                    headers={"Authorization": "Bearer " + key,
                             "User-Agent": "LaDiscoteca"})
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        info = json.loads(
                            r.read().decode("utf-8", "replace") or "{}")
                    break
                except Exception:
                    info = None
            if info is None:
                continue
            log("freeai: job status=%s shape=%s"
                % (_mvsep_status(info) or "?", _mvsep_shape(info)),
                folder.name)
            cands = _freeai_candidates(info)
            if _mvsep_status(info) in ("failed", "error"):
                raise RuntimeError("freeai job failed")
        if not cands:
            raise RuntimeError("freeai: no instrumental URL (shape logged)")
        tick(90)
        raw = folder / "freeai.raw"
        tmp = folder / "instrumental.tmp.mp3"
        last_err = None
        for url in cands:
            try:
                req = urllib.request.Request(
                    url, headers={"Authorization": "Bearer " + key,
                                  "User-Agent": "LaDiscoteca"})
                with urllib.request.urlopen(req, timeout=180) as r, \
                        open(raw, "wb") as f:
                    shutil.copyfileobj(r, f, 1024 * 256)
                if raw.stat().st_size < 10000:
                    raise RuntimeError("freeai download too small")
                enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(raw),
                           "-codec:a", "libmp3lame", "-b:a", "192k",
                           str(tmp)],
                          timeout=180, cancel_check=cancel_check)
                if enc.returncode != 0 or not valid_audio(tmp) or (
                        duration and ffprobe_available()
                        and not duration_close(probed_duration_cached(tmp),
                                               duration)):
                    raise RuntimeError("freeai download invalid")
                break
            except Exception as e:
                last_err = e
                log("freeai: download candidate failed: %s"
                    % str(e)[:160], folder.name)
                tmp.unlink(missing_ok=True)
        else:
            raw.unlink(missing_ok=True)
            raise RuntimeError("freeai download failed: %s" % last_err)
        raw.unlink(missing_ok=True)
        tmp.replace(folder / "instrumental.mp3")
        _write_strip_stamp(folder)
        (folder / "instrumental.failed.json").unlink(missing_ok=True)
        log("freeai strip done in %.0fs" % (mono() - started), folder.name)
        tick(100)
        return True
    except Exception as e:
        log("freeai strip failed:", str(e)[:200])
        _API_FAILED.add("freeai:" + str(folder))
        return False

def strip_vocals_cloud(folder, original, duration, cancel_check=None,
                       progress=None):
    """Cloud only (user): chosen provider first (controller toggle,
    persisted), other free provider as fallback, then paid backups.
    Auto = MVSep (50 free/day) -> Free.ai (~10 free/day)."""
    order = [("mvsep", _mvsep_key, strip_vocals_mvsep),
             ("freeai", _freeai_key, strip_vocals_freeai)]
    chosen = STATE.get("strip_provider", "auto")
    if chosen == "freeai":
        order.reverse()
    log("strip provider order: %s (setting=%s)"
        % (" -> ".join(n for n, _, _ in order), chosen), folder.name)
    for _name, _key, _fn in order:
        if _key() and _fn(folder, original, duration, cancel_check, progress):
            return True
    if _stemsplit_key() and strip_vocals_stemsplit(
            folder, original, duration, cancel_check, progress):
        return True
    if _music_ai_key() and strip_vocals_api(
            folder, original, duration, cancel_check, progress):
        return True
    return False

# --- Music.AI (Moises API) cloud stripper -------------------------------
# User chose a third-party API 2026-12-25: local MDX took ~4 min and
# backing vocals stayed audible. Music.AI pay-as-you-go, instrumental
# stem listed $0.05/min (music.ai/pricing, checked 2026-12-25); the
# vocals+accompaniment workflow may bill both stems. Key comes ONLY
# from MUSIC_AI_API_KEY in ~/.config/la-discoteca.env (chmod 600),
# never chat, never logged. Any API failure falls back to local MDX.
_API_FAILED = set()  # "provider:folder" already failed this run

def _music_ai_key():
    return os.environ.get("MUSIC_AI_API_KEY", "").strip()

def _api_req(method, url, key, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": key,
        **({"Content-Type": "application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")

def strip_vocals_api(folder, original, duration, cancel_check=None,
                     progress=None):
    """Upload -> Music.AI job -> download accompaniment. True on success."""
    key = _music_ai_key()
    if not key or ("musicai:" + str(folder)) in _API_FAILED:
        return False
    workflow = os.environ.get("MUSIC_AI_WORKFLOW",
                              "music-ai/stems-vocals-accompaniment")
    started = mono()
    try:
        if progress:
            try: progress(5)
            except Exception: pass
        up = _api_req("GET", "https://api.music.ai/v1/upload", key)
        upload_url, download_url = up["uploadUrl"], up["downloadUrl"]
        # Signed-URL PUT of the raw file (no auth header on storage URL).
        data = Path(original).read_bytes()
        req = urllib.request.Request(upload_url, data=data, method="PUT")
        with urllib.request.urlopen(req, timeout=300) as r:
            r.read()
        if cancel_check and cancel_check():
            return False
        job = _api_req("POST", "https://api.music.ai/v1/job", key, {
            "name": "la-discoteca-%s" % folder.name,
            "workflow": workflow,
            "params": {"inputUrl": download_url}})
        job_id = job["id"]
        log("music.ai job started", job_id)
        deadline = mono() + max(300, int((duration or 180) * 2) + 180)
        result = None
        while mono() < deadline:
            if cancel_check and cancel_check():
                try:
                    _api_req("DELETE",
                             "https://api.music.ai/v1/job/" + job_id, key)
                except Exception:
                    pass
                return False
            time.sleep(4)
            info = _api_req("GET", "https://api.music.ai/v1/job/" + job_id,
                            key)
            status = info.get("status")
            if progress:
                try: progress(min(90, 10 + int((mono() - started) / 2)))
                except Exception: pass
            if status == "SUCCEEDED":
                result = info.get("result") or {}
                break
            if status == "FAILED":
                raise RuntimeError("music.ai job failed: %s"
                                   % (info.get("error") or {}).get("code"))
        if not result:
            raise RuntimeError("music.ai job timed out")
        url = None
        for k in ("accompaniments", "accompaniment", "instrumental",
                  "instruments", "other", "no_vocals"):
            if isinstance(result.get(k), str) and result[k].startswith("http"):
                url = result[k]; break
        if not url:  # last resort: any result URL that is not the vocals
            for k, v in result.items():
                if "vocal" not in k.lower() and isinstance(v, str) \
                        and v.startswith("http"):
                    url = v; break
        if not url:
            raise RuntimeError("music.ai result has no accompaniment: %s"
                               % sorted(result))
        raw = folder / "api_instrumental.raw"
        req = urllib.request.Request(url, headers={"User-Agent": "LaDiscoteca"})
        with urllib.request.urlopen(req, timeout=300) as r, \
                open(raw, "wb") as f:
            shutil.copyfileobj(r, f, 1024 * 256)
        tmp = folder / "instrumental.tmp.mp3"
        enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(raw),
                   "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)],
                  timeout=180, cancel_check=cancel_check)
        raw.unlink(missing_ok=True)
        if enc.returncode != 0 or not valid_audio(tmp) or (
                duration and ffprobe_available()
                and not duration_close(probed_duration_cached(tmp), duration)):
            tmp.unlink(missing_ok=True)
            raise RuntimeError("music.ai download invalid")
        tmp.replace(folder / "instrumental.mp3")
        Path(str(tmp) + ".ok").unlink(missing_ok=True)
        _write_strip_stamp(folder)
        (folder / "instrumental.failed.json").unlink(missing_ok=True)
        log("music.ai strip done in %.0fs" % (mono() - started), folder.name)
        if progress:
            try: progress(100)
            except Exception: pass
        return True
    except Exception as e:
        # Never log the key: exception text from urllib has no headers.
        log("music.ai strip failed, falling back to local:", str(e)[:200])
        _API_FAILED.add("musicai:" + str(folder))
        return False

def strip_vocals_progressive(folder, sid, instance, original, duration,
                             cancel_check=None, progress=None):
    """Segment MDX strip with progressive start. Returns True only when
    the full instrumental.mp3 is ready; partials publish along the way.
    Any segment failure after the first returns False and the caller
    swaps back to the original at the current position (never silence,
    never a queue advance at a segment boundary)."""
    if strip_vocals_cloud(folder, original, duration,
                          cancel_check, progress):
        return True
    if _cloud_only():
        log("cloud stripping failed; cloud-only, no local fallback", sid)
        return False
    if not _mdx_available() or not duration \
            or duration < PROGRESSIVE_MIN_S or duration > 900:
        return strip_vocals(folder, original, duration, cancel_check, progress)
    seg_len = float(PROGRESSIVE_SEG_S)
    starts = []
    t = 0.0
    while t < duration - 1:
        starts.append(t); t += seg_len
    parts = []
    threshold = [float(PROGRESSIVE_SEG_S)]  # refined after segment 0 timing
    strip_started = mono()
    def _cleanup():
        for p in parts:
            p.unlink(missing_ok=True)
            Path(str(p) + ".ok").unlink(missing_ok=True)
        for pat in ("instrumental.seg*.mp3", "instrumental.prog*.mp3*",
                    "instrumental.partial.*", "seg_in.wav*", "seg_raw.mp3*",
                    "seg_tail.mp3*"):
            for p in folder.glob(pat):
                p.unlink(missing_ok=True)
    _cleanup()  # stale segments/progs from a previous failed strip
    try:
        for i, start in enumerate(starts):
            if cancel_check and cancel_check():
                _cleanup(); return False
            end = min(duration, start + seg_len)
            ctx_start = max(0.0, start - PROGRESSIVE_CTX_S)
            ctx_end = min(duration, end + PROGRESSIVE_CTX_S)
            seg_in = folder / "seg_in.wav"
            r = run(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % ctx_start,
                     "-i", str(original), "-t", "%.3f" % (ctx_end - ctx_start),
                     "-ac", "2", "-ar", "44100", str(seg_in)],
                    timeout=120, cancel_check=cancel_check)
            if r.returncode != 0 or not valid_audio(seg_in):
                log("progressive: segment extract failed", i)
                if i == 0:
                    _cleanup()
                    return strip_vocals(folder, original, duration,
                                        cancel_check, progress)
                return False
            def _seg_progress(pct, start=start, end=end):
                if progress:
                    progress(min(99, int((start + (end - start)
                                          * pct / 100.0) / duration * 100)))
            ok = strip_vocals_mdx(folder, seg_in, ctx_end - ctx_start,
                                  cancel_check=cancel_check,
                                  progress=_seg_progress,
                                  out_name="seg_raw.mp3", write_stamp=False, no_peak=True)
            seg_in.unlink(missing_ok=True)
            if not ok:
                if cancel_check and cancel_check():
                    _cleanup(); return False
                log("progressive: segment strip failed", i)
                if i == 0:
                    _cleanup()
                    return strip_vocals(folder, original, duration,
                                        cancel_check, progress)
                return False
            part = folder / ("instrumental.seg%d.mp3" % i)
            r = run(["ffmpeg", "-y", "-v", "error", "-i",
                     str(folder / "seg_raw.mp3"),
                     "-ss", "%.3f" % (start - ctx_start),
                     "-t", "%.3f" % (end - start),
                     "-codec:a", "libmp3lame", "-b:a", "192k", str(part)],
                    timeout=120, cancel_check=cancel_check)
            (folder / "seg_raw.mp3").unlink(missing_ok=True)
            if r.returncode != 0 or not valid_audio(part):
                log("progressive: segment trim failed", i)
                if i == 0 and not (cancel_check and cancel_check()):
                    # First-segment failure falls back to a whole-song
                    # strip, like extract/strip failure above; only
                    # later failures keep the published prog prefix.
                    _cleanup()
                    return strip_vocals(folder, original, duration,
                                        cancel_check, progress)
                return False
            parts.append(part)
            if i == 0:
                # Measured strip rate (s of work per s of audio, incl.
                # model reload): start threshold keeps the frontier
                # ahead of playback even when stripping is slower than
                # realtime (low-RAM Python path ~1.6x).
                rate = max(0.2, (mono() - strip_started) / max(1.0, end))
                if rate > 1.0:
                    threshold[0] = min(duration, max(
                        float(PROGRESSIVE_SEG_S),
                        duration * (1 - 1.0 / rate) + 15))
                log("progressive: strip rate %.2fx, start threshold %.0fs"
                    % (rate, threshold[0]), sid)
            if end < duration - 1 and threshold[0] < duration - 20:
                if _should_splice(sid, instance, end, threshold[0]):
                    prog = folder / ("instrumental.prog%d.mp3" % i)
                    if not _splice_prog(parts, original, end, prog,
                                        cancel_check) \
                            or (ffprobe_available() and not duration_close(
                                probed_duration_cached(prog), duration)):
                        log("progressive: prog splice failed", i)
                        if i == 0 and not (cancel_check and cancel_check()):
                            _cleanup()
                            return strip_vocals(folder, original, duration,
                                                cancel_check, progress)
                        return False
                    # Keep last two prog files: a TV Range reconnect to
                    # the previous URL must not 404.
                    for old in folder.glob("instrumental.prog*.mp3"):
                        m = re.fullmatch(r"instrumental\.prog(\d+)\.mp3", old.name)
                        if m and int(m.group(1)) < i - 1:
                            old.unlink(missing_ok=True)
                            Path(str(old) + ".ok").unlink(missing_ok=True)
                    _publish_partial(sid, instance, end, i, threshold[0])
                else:
                    _publish_partial(sid, instance, end, None, threshold[0])
            if progress:
                try: progress(min(99, int(end / duration * 100)))
                except Exception: pass
        # All segments stripped: assemble the full instrumental.
        target = folder / "instrumental.mp3"
        if not _concat_mp3(parts, target, cancel_check):
            log("progressive: final concat failed")
            return False
        if ffprobe_available() and not duration_close(
                probed_duration_cached(target), duration):
            log("progressive: final duration mismatch")
            target.unlink(missing_ok=True)
            return False
        _write_strip_stamp(folder)
        (folder / "instrumental.failed.json").unlink(missing_ok=True)
        _cleanup()
        if progress:
            try: progress(100)
            except Exception: pass
        return True
    except Exception as e:
        log("progressive strip failed:", e)
        return False

def strip_vocals(folder, original, duration, cancel_check=None, progress=None):
    """MDX (fast) -> Demucs (fallback) instrumental.mp3."""
    # Raw in+out are ~0.7MB/s of song plus the mp3: stripping onto a
    # nearly-full disk failed mid-write and marked the song failed.
    try:
        free_mb = shutil.disk_usage(DATA).free // (1024 * 1024)
    except Exception:
        free_mb = None
    if free_mb is not None and free_mb < (duration or 180) * 0.75 + 100:
        log("strip skipped: only %dMB disk free" % free_mb)
        return False
    if strip_vocals_cloud(folder, original, duration,
                          cancel_check, progress):
        return True
    if _cloud_only():
        log("cloud stripping failed; cloud-only, no local fallback")
        return False
    if strip_vocals_mdx(folder, original, duration, cancel_check, progress):
        return True
    if cancel_check and cancel_check():
        return False
    if free_ram_mb() < DEMUCS_MIN_FREE_MB:
        # The 1200MB guard belongs to Demucs/PyTorch only. It used to gate
        # the whole karaoke path, so at ~1000MB available (Chromebook with
        # Chrome open) MDX was never even attempted and the song played
        # unstripped. MDX is attempted down to MDX_MIN_FREE_MB; if it
        # fails at low RAM, do not pile Demucs on top, and do not mark
        # the song failed -- low RAM is transient, retry next play.
        log("demucs skipped: low RAM (%dMB available)" % free_ram_mb())
        return False
    outdir = folder / "demucs"
    shutil.rmtree(outdir, ignore_errors=True)
    started = mono()
    # Measured on Chromebook N100: ~0.8x song length. Estimate only.
    expected = max(20.0, (duration or 180) * 0.85)
    stop_evt = threading.Event()
    def _tick():
        while not stop_evt.wait(3):
            if progress:
                try: progress(min(95, int((mono() - started) / expected * 100)))
                except Exception: pass
    ticker = threading.Thread(target=_tick, daemon=True); ticker.start()
    try:
        overlap = os.environ.get("DEMUCS_OVERLAP") or "0.1"
        r = run([sys.executable, "-m", "demucs", "--two-stems", "vocals",
                 "-n", os.environ.get("DEMUCS_MODEL") or "htdemucs",
                 "--segment", "7", "--overlap", overlap,
                 "-o", str(outdir), str(original)],
                timeout=DEMUCS_TIMEOUT_S, cancel_check=cancel_check)
    finally:
        stop_evt.set()
    if cancel_check and cancel_check():
        shutil.rmtree(outdir, ignore_errors=True)
        return False
    found = []
    if outdir.is_dir():
        for f in outdir.rglob("no_vocals.wav"):
            if valid_audio(f) and (r.returncode == 0
                    or duration_close(probed_duration_cached(f), duration)):
                found.append(f)
    ok = False
    if found:
        target = folder / "instrumental.mp3"
        tmp = folder / "instrumental.tmp.mp3"
        enc = run(["ffmpeg", "-y", "-v", "error", "-i", str(found[0]),
                   "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)],
                  timeout=180, cancel_check=cancel_check) if shutil.which("ffmpeg") else None
        if enc is not None and enc.returncode == 0 and valid_audio(tmp):
            tmp.replace(target); Path(str(tmp)+".ok").unlink(missing_ok=True); ok = True
        else:
            tmp.unlink(missing_ok=True)
            atomic_copy(found[0], folder / "instrumental.wav")
            ok = valid_audio(folder / "instrumental.wav")
        if ok:
            _write_strip_stamp(folder)
            (folder / "instrumental.failed.json").unlink(missing_ok=True)
    if not ok and r.returncode != -2 and not (cancel_check and cancel_check()):
        _demucs_mark_failed(folder, original)
        log("demucs failed:", (r.stderr or "")[-300:])
    shutil.rmtree(outdir, ignore_errors=True)
    if ok and progress:
        try: progress(100)
        except Exception: pass
    return ok

def _strip_and_swap(folder, sid, original, duration, instance):
    """Background Demucs; swap TV from fast/original to karaoke in place."""
    with STRIP_LOCK:
        try:
            if _instrumental_current(folder):
                ok = True
            else:
                def cancelled():
                    if _shutting_down.is_set(): return True
                    with LOCK:
                        song = STATE.get("song") or {}
                        if song.get("id") == sid and song.get("instance") == instance \
                                and STATE["status"] in ("playing", "paused"):
                            return False
                        if sid == STATE.get("_processing_key"):
                            return False
                        return True  # not current/processing: nobody needs it
                def progress(pct):
                    with LOCK:
                        song = STATE.get("song") or {}
                        if song.get("id") == sid and song.get("instance") == instance \
                                and STATE["status"] in ("playing", "paused"):
                            if STATE.get("waiting_strip"):
                                STATE["message"] = ("Stripping vocals… %d%% "
                                                    "(waiting to start)" % pct)
                            elif song.get("partial_until"):
                                STATE["message"] = "Stripping ahead… %d%%" % pct
                            else:
                                STATE["message"] = "Stripping vocals… %d%%" % pct
                ok = strip_vocals_progressive(
                    folder, sid, instance, original, duration,
                    cancel_check=cancelled, progress=progress)
            if not ok:
                with LOCK:
                    song = STATE.get("song") or {}
                    if song.get("id") == sid and song.get("instance") == instance \
                            and STATE["status"] in ("playing", "paused"):
                        if song.get("partial_until"):
                            # Progressive strip died after publishing:
                            # keep playing the prog splice (stripped
                            # prefix + original tail), never swap back
                            # or end at the frontier.
                            STATE["message"] = (
                                "Could not strip vocals fully — vocals "
                                "return after %.0fs."
                                % _clamp_duration(song.get("partial_until")))
                            return
                        # A prog splice exists but was never loaded
                        # (frontier behind the playhead at publish, then
                        # a seek back): load it now rather than playing
                        # vocals over a stripped prefix we already have.
                        ready_until = _clamp_duration(
                            song.get("partial_ready_until"))
                        ready_seg = song.get("partial_ready_seg")
                        pos = now_pos() if STATE["playing"] \
                            else STATE["position"]
                        prog = folder / ("instrumental.prog%d.mp3" % ready_seg) \
                            if isinstance(ready_seg, int) else None
                        try:
                            prog_ok = prog is not None and prog.is_file() \
                                and prog.stat().st_size >= 2000
                        except OSError:
                            prog_ok = False
                        if prog_ok and ready_until > pos:
                            song = dict(song); song["karaoke"] = True
                            song["partial_until"] = ready_until
                            song["partial_seg"] = ready_seg
                            song["audio_url"] = (
                                "/audio/" + sid
                                + "?mode=prog&seg=%d&v=%d"
                                % (ready_seg, instance))
                            song["start_pos"] = round(pos, 2)
                            STATE["song"] = song
                            STATE["position"] = pos
                            STATE["position_at"] = mono()
                            set_command("load", song)
                            STATE["message"] = (
                                "Could not strip vocals fully — vocals "
                                "return after %.0fs." % ready_until)
                            return
                        STATE["message"] = "Could not strip vocals fully."
                return
            with LOCK:
                song = STATE.get("song") or {}
                if song.get("id") != sid or song.get("instance") != instance \
                        or STATE["status"] not in ("playing", "paused"):
                    return  # cached for replay; do not hijack playback
                pos = now_pos()
                dur = _clamp_duration(song.get("duration"))
                if dur and pos > dur - 2:
                    STATE["message"] = ""; return
                pos = min(pos, max(0, dur - 1)) if dur else pos
                song = dict(song); song["karaoke"] = True
                song.pop("partial_until", None)
                song.pop("partial_ready_until", None)
                song["audio_url"] = "/audio/" + sid + "?mode=karaoke&v=%d-final" % instance
                song["start_pos"] = round(pos, 2)
                STATE["song"] = song; STATE["message"] = ""
                STATE["position"] = pos; STATE["position_at"] = mono()
                set_command("load", song)
                log("karaoke ready, swapped at %.1fs" % pos, sid)
        finally:
            requeue = None
            with LOCK:
                song = STATE.get("song") or {}
                if song.get("id") == sid and song.get("instance") not in (None, instance) \
                        and STATE["status"] in ("playing", "paused") \
                        and not _instrumental_current(folder):
                    requeue = song.get("instance")
                if _STRIPPING.get(sid) == instance:
                    # Reserve for the requeue in the same critical section:
                    # a gap with sid absent from _STRIPPING would let the
                    # wait-hold release before the new instance's strip.
                    if requeue is not None:
                        _STRIPPING[sid] = requeue
                    else:
                        del _STRIPPING[sid]
                else:
                    requeue = None  # someone else owns the strip slot now
            if requeue is not None and not _start_thread(
                    _strip_and_swap, args=(folder, sid, original, duration, requeue)):
                with LOCK:
                    if _STRIPPING.get(sid) == requeue:
                        _STRIPPING.pop(sid, None)

def queue_strip(folder, sid, original, duration, instance):
    with LOCK:
        if sid in _STRIPPING:
            return  # finishing strip re-queues if instance changed
        _STRIPPING[sid] = instance
    if not _start_thread(_strip_and_swap, args=(folder, sid, original, duration, instance)):
        with LOCK:
            _STRIPPING.pop(sid, None)

def maybe_prefetch():
    """Prepare queue[0] (download + strip) while current song plays."""
    with LOCK:
        if STATE["status"] not in ("playing", "paused") or not STATE["queue"]:
            return
        job = dict(STATE["queue"][0])
        key = job_key(job)
        if not key or key in _PREFETCHING:
            return
        _PREFETCHING.add(key)
        seq = STATE["job_seq"]; gen = _prefetch_gen[0]
    job["_prefetch"] = True; job["_seq"] = seq; job["_prefetch_gen"] = gen
    def _run():
        try:
            # JOB_LOCK serialises with real jobs; a real Play bumps job_seq,
            # which makes this prefetch stale and cancels its subprocesses --
            # unless the advance is TO this song (processing key matches):
            # cancelling then threw away a nearly-done strip and the real
            # job re-stripped from scratch while the user waited.
            while not JOB_LOCK.acquire(timeout=0.5):
                with LOCK:
                    if gen != _prefetch_gen[0]:
                        return
                    if STATE["job_seq"] != seq and \
                            STATE.get("_processing_key") != key:
                        return
            try:
                _process_song(job)
            finally:
                JOB_LOCK.release()
        finally:
            with LOCK:
                _PREFETCHING.discard(key)
    if not _start_thread(_run):
        with LOCK:
            _PREFETCHING.discard(key)


def process_song(job):
    # A superseded job must abandon while WAITING, not queue a thread
    # behind a 30-minute Demucs run: repeated Play presses otherwise pile
    # up unbounded threads that each wake, check stale, and only then die.
    seq = job.get("_seq")
    while not JOB_LOCK.acquire(timeout=0.5):
        with LOCK:
            if seq is not None and seq != STATE["job_seq"]:
                return
    try:
        _process_song(job)
    finally:
        JOB_LOCK.release()
def _process_song(job):
    """job: {url|local_file, karaoke, title?} Runs in background thread."""
    karaoke = job.get("karaoke", True)
    prefetch = bool(job.get("_prefetch"))
    seq = job.get("_seq")
    def stale():
        if _shutting_down.is_set():
            return True
        with LOCK:
            if prefetch and job.get("_prefetch_gen") != _prefetch_gen[0]:
                return True  # prefetched song was removed from the queue
            if seq is None or seq == STATE["job_seq"]:
                return False
            # Advance/play of this same song: keep preparing it instead of
            # cancelling a nearly-done download/strip and starting over.
            return not (prefetch and STATE.get("_processing_key") == job_key(job))
    try:
        with LOCK:
            if stale():
                return
            if not prefetch:
                STATE["status"] = "processing"; STATE["playing"] = False
                STATE["message"] = "Starting…"
                STATE["_processing_key"] = job.get("_key")
        STATE["deps"] = deps_cached()
        local = job.get("local_file") if isinstance(job.get("local_file"), str) else None
        job_title = _truncate(job.get("title"), TITLE_MAX) or None
        if local:
            inbox = (DATA / "inbox").resolve()
            src = (inbox / Path(str(local)).name).resolve()
            if src.parent != inbox or not src.is_file():
                raise RuntimeError("Local file not found in the upload inbox.")
            if src.suffix.lower() not in _AUDIO_EXTS:
                # Uploads are suffix-checked, but never trust the inbox
                # contents alone: a stray file there must not be served.
                raise RuntimeError("That uploaded file is not an audio file the server accepts.")
            sid = local_sid(src)
            title = job_title or _truncate(src.stem, TITLE_MAX) or "Uploaded song"
            artist, duration = "", 0
            folder = DATA / sid; folder.mkdir(exist_ok=True)
            original = folder / ("original" + src.suffix.lower())
            if not original.exists() or not valid_audio(original):
                if not valid_audio(src, write_marker=False):
                    # Keep the inbox file: it is the only copy, and deleting
                    # it here would make a bad/truncated upload unrecoverable.
                    raise RuntimeError("That uploaded file does not look like playable audio. "
                                       "Upload a complete .mp3/.m4a/.wav/.opus/.ogg/.flac file.")
                # Copy is tmp+replace alongside any old copy: budget 2x size.
                require_disk(int(src.stat().st_size * 2 / (1024 * 1024)) + 100,
                             "copying the uploaded song")
                atomic_copy(src, original)
            if not valid_audio(original):
                _discard_audio(original)
                raise RuntimeError("The uploaded song could not be stored as playable audio; "
                                   "the upload was kept in the inbox. Try uploading it again.")
            duration = probed_duration_cached(original)
            # Inbox copy is redundant only once the cached copy is proven
            # valid (above), and unless the same file is queued again.
            with LOCK:
                still_queued = any(Path(str(q.get("local_file") or "")).name == src.name
                                   for q in STATE["queue"])
            if not still_queued:
                src.unlink(missing_ok=True)
        else:
            url = job.get("url", "")
            vid = yt_id(url)
            if not vid:
                raise RuntimeError(yt_reject_reason(url) or "That does not look like a YouTube link.")
            sid = vid
            folder = DATA / sid; folder.mkdir(exist_ok=True)
            meta_file = folder / "meta.json"
            title, artist, duration = job_title or vid, "", 0
            original = find_original(folder)
            if original is not None and not valid_audio(original):
                log("discarding invalid cached audio", original); _discard_audio(original); original = None
            meta_ok = False
            if meta_file.exists():
                # Capped read: a corrupt multi-GB meta.json must not OOM.
                meta = _read_json(meta_file, {})
                if meta:
                    meta_ok = True
                    # A string/NaN duration here used to crash/poison /state.
                    title = _truncate(meta.get("title"), TITLE_MAX) or title
                    artist = _truncate(meta.get("artist"), ARTIST_MAX)
                    duration = _clamp_duration(meta.get("duration"))
                else:
                    meta_file.unlink(missing_ok=True)  # corrupt cache: regenerate
                    duration = 0
            _probed = probed_duration_cached(original) if original is not None else 0
            if original is not None and duration and ffprobe_available() \
                    and _probed > 0 and not duration_close(_probed, duration):
                # Cached by an older version from a truncated download: it
                # passes valid_audio (>0s) but is far shorter than the song.
                log("discarding truncated cached audio", original)
                _discard_audio(original); original = None
            if original is None:
                if not STATE["deps"]["yt_dlp"]:
                    raise RuntimeError("yt-dlp is not installed on the server. See README (pip install yt-dlp), or upload a local audio file to test.")
                if not pot_ok():
                    log("warning: PO-token provider not responding on :4416 - YouTube may 403")
                # --max-filesize 300M plus the mp3 conversion temp alongside.
                require_disk(600, "the download")
                base = _ytdlp_base()
                # !is_live: a live stream otherwise downloads until the 600s
                # timeout, three attempts in a row. Duration cap likewise.
                match = "!is_live" + (" & duration <= %d" % MAX_DURATION_S if MAX_DURATION_S else "")
                common = ["-f", "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
                          "-N", "4", "--write-info-json",
                          "--match-filter", match, "--max-filesize", "300M",
                          "--retries", "3", "--fragment-retries", "3",
                          "--socket-timeout", "30", "--no-warnings", "--no-playlist",
                          "-o", str(folder / "original.%(ext)s"), "--", yt_url(vid)]
                attempts = [[], ["--extractor-args", "youtube:player_client=android_vr,web_safari,tv"],
                            ["--extractor-args", "youtube:player_client=ios,mweb"]]
                r = None
                for i, extra in enumerate(attempts):
                    if stale(): return
                    with LOCK:
                        if not prefetch: STATE["message"] = "Downloading…" if i == 0 else "Download hit a snag, retrying another way…"
                    for part in folder.glob("*.part"): part.unlink(missing_ok=True)
                    r = run(base + extra + common, timeout=600, cancel_check=stale)
                    if stale(): return
                    original = find_original(folder)
                    if original is not None:
                        # A nonzero yt-dlp exit can still leave a truncated
                        # original.mp3 that passes valid_audio and would be
                        # cached forever. Accept only a clean exit, or a
                        # probed length matching the metadata duration.
                        meta_dur = _clamp_duration(_read_info_meta(folder).get("duration")) or duration
                        if valid_audio(original) and (r.returncode == 0
                                or duration_close(probed_duration_cached(original), meta_dur)):
                            break
                        log("discarding incomplete download (rc=%s)" % r.returncode, original)
                        _discard_audio(original); original = None
                    log("yt-dlp attempt", i + 1, "failed:", (r.stderr or "")[-200:])
                    if is_terminal_ytdlp_error((r.stderr or "") + (r.stdout or "")):
                        break  # age/private/live/upcoming: other clients won't fix it
                if original is None:
                    raise RuntimeError(friendly_ytdlp_error((r.stderr or "") + (r.stdout or "")))
                # Subtitles optional + slow (up to 120s): background thread
                # parallel with stripping/playback, never on the critical path.
                if not stale():
                    def _subs(folder=folder, vid=vid, base=base):
                        try:
                            run(base + ["--skip-download", "--write-subs", "--write-auto-subs",
                                        "--sub-langs", "en,hi,es", "--sub-format", "vtt",
                                        "--ignore-errors", "--no-warnings", "--socket-timeout", "20",
                                        "-o", str(folder / "original.%(ext)s"), "--", yt_url(vid)],
                                timeout=120)
                        except Exception:
                            pass
                    _start_thread(_subs)
                if (folder / "original.info.json").exists():
                    meta = _read_info_meta(folder)
                    title = _truncate(next((meta[k] for k in ("track", "title")
                                  if isinstance(meta.get(k), str) and meta[k]), title), TITLE_MAX) or title
                    artist = _truncate(next((meta[k] for k in ("artist", "uploader")
                                   if isinstance(meta.get(k), str) and meta[k]), ""), ARTIST_MAX)
                    # Probed length wins over metadata: if YouTube's stated
                    # duration disagrees with the actual audio by more than
                    # the truncation tolerance, storing the metadata value
                    # made every replay discard + re-download the song.
                    duration = probed_duration_cached(original) \
                        or _clamp_duration(meta.get("duration")) or duration
                    atomic_write(meta_file, _dumps({"title": title, "artist": artist,
                                                    "duration": duration}))
                    meta_ok = True

        if stale(): return
        # Actual audio length is authoritative for playback/watchdog and for
        # the instrumental truncation check; metadata is only a fallback.
        # (Marker-cached, so this is not an ffprobe per replay.)
        duration = probed_duration_cached(original) or _clamp_duration(duration)
        title = _truncate(title, TITLE_MAX) or sid
        artist = _truncate(artist, ARTIST_MAX)
        if not local and not meta_ok:
            # Cached audio with missing/corrupt meta: regenerate it now, or
            # every replay shows the video id as the title forever.
            try:
                atomic_write(meta_file, _dumps({"title": title, "artist": artist,
                                                "duration": duration}))
            except Exception:
                pass
        audio_file = original
        karaoke_note = ""
        pending_strip = False
        # Already a karaoke/instrumental/backing track: play the upload
        # as-is, no stripping, no strip-wait hold. karaoke stays True
        # (that is what the user asked for); only the audio source is
        # the original file. Lyrics below are unaffected. Checked
        # against job_title too: cached audio with missing meta has
        # only the search-result title to go on.
        as_is = bool(karaoke) and (already_instrumental(title, artist)
                                   or already_instrumental(job_title))
        if as_is:
            log("already karaoke/instrumental, skipping vocal strip:", title)
        elif karaoke:
            instrumental = _instrumental_current(folder)
            if instrumental is not None and (not valid_audio(instrumental)
                    or (duration and ffprobe_available()
                        and probed_duration_cached(instrumental) > 0
                        and not duration_close(probed_duration_cached(instrumental), duration))):
                log("discarding invalid/truncated cached instrumental", sid)
                _discard_audio(instrumental); instrumental = None
            if instrumental is not None:
                audio_file = instrumental
            elif not duration or _demucs_recently_failed(folder, original) \
                    or ((_mdx_available() and duration <= 900)
                        and free_ram_mb() < MDX_MIN_FREE_MB) \
                    or ((not _mdx_available() or duration > 900)
                        and (duration > DEMUCS_MAX_S
                             or not STATE["deps"]["demucs"]
                             or free_ram_mb() < DEMUCS_MIN_FREE_MB)):
                # RAM guard is per-engine: the old blanket 1200MB gate
                # skipped MDX entirely at ~1000MB available on the
                # Chromebook (Chrome open), so songs played unstripped
                # with no strip ever attempted. MDX attempts down to
                # MDX_MIN_FREE_MB; Demucs still needs DEMUCS_MIN_FREE_MB
                # (enforced again in strip_vocals before the fallback).
                karaoke_note = ("Vocals NOT stripped (low memory). Playing original."
                                if free_ram_mb() < DEMUCS_MIN_FREE_MB
                                else "Vocals NOT stripped. Playing original.")
                karaoke = False
            elif prefetch:
                # Nobody waiting: strip now so queue advance is instant.
                # STRIP_LOCK: background swap-strip must not run a second
                # Demucs in parallel (RAM/CPU on N100/Pi).
                with STRIP_LOCK:
                    stripped = (not stale() and strip_vocals(
                        folder, original, duration, cancel_check=stale))
                if stripped:
                    audio_file = _instrumental_file(folder) or original
                else:
                    karaoke = False
            else:
                # Original plays while the real stripper works; swap in
                # place when ready. No centre-cancel: quality too low.
                karaoke_note = "Stripping vocals… 0%"
                pending_strip = True

        if stale(): return
        lyrics_file = folder / "lyrics.json"
        if lyrics_file.exists() and not valid_lyrics_file(lyrics_file, allow_none=True):
            lyrics_file.unlink(missing_ok=True)
        lyrics_started = False
        if not lyrics_file.exists():
            # Lyrics are optional: failing to spawn their thread must not
            # fail the song itself.
            lyrics_started = _queue_lyrics(
                folder, sid, title, artist, duration, original, local)
        # Hold playback until lyrics are ready (fresh "none" record counts
        # as ready) and, for karaoke, until stripping finishes. Prefetch
        # prepares both during the previous song, so this usually only
        # bites on a cold play -- which is exactly when the song used to
        # progress unstripped/without lyrics. Timeouts + Resume override
        # mean it can never stick.
        with LOCK:
            lyrics_inflight = sid in _lyrics_inflight
        wait_lyrics = not valid_lyrics_file(lyrics_file, allow_none=True) \
            and (lyrics_started or lyrics_inflight)

        if stale(): return
        try: os.utime(folder, None)  # LRU: replayed songs survive cleanup
        except Exception: pass
        keep = {sid}
        with LOCK:
            queued = list(STATE["queue"])  # snapshot: handlers mutate under LOCK
        for q in queued:
            keep.add(yt_id(q.get("url") or ""))
            if q.get("local_file"):
                p = DATA / "inbox" / Path(str(q["local_file"])).name
                if p.is_file():
                    keep.add(local_sid(p))
        cleanup_cache(keep_ids=keep)
        if prefetch:
            return
        with LOCK:
            if stale():
                return
            STATE["_play_seq"] += 1
            instance = STATE["_play_seq"]
            # v=<instance>: replaying the same song changes the TV's song key,
            # so it reloads even if the load command was overwritten in the
            # single command slot before the TV polled (volume/pause race).
            song = {"id": sid, "title": title, "artist": artist, "duration": duration,
                    "karaoke": karaoke, "instance": instance,
                    # as_is: force mode=original so a stale cached
                    # instrumental from an earlier strip is not served
                    # instead of the karaoke track itself.
                    "audio_url": "/audio/" + sid + ("?mode=karaoke" if karaoke and not as_is else "?mode=original")
                                 + "&v=%d" % instance,
                    "lyrics_url": "/lyrics/" + sid}
            STATE["song"] = song
            STATE["position"] = 0.0; STATE["position_at"] = mono()
            STATE["_song_started_mono"] = mono()
            STATE["_pos_frozen"] = _tv_stale()
            STATE["_processing_key"] = None
            STATE["failures"] = 0
            _clear_wait_locked()
            if wait_lyrics or pending_strip:
                now = mono()
                STATE["waiting_lyrics"] = bool(wait_lyrics)
                STATE["waiting_strip"] = bool(pending_strip)
                STATE["_wait_instance"] = instance
                STATE["_lyrics_wait_deadline"] = now + LYRICS_WAIT_S if wait_lyrics else 0.0
                STATE["_strip_wait_deadline"] = (
                    now + min(STRIP_WAIT_MAX_S, max(120.0, duration * 2.2 + 60))
                    if pending_strip else 0.0)
                STATE["_wait_release_message"] = "" if pending_strip else karaoke_note
                STATE["status"] = "paused"; STATE["playing"] = False
                STATE["message"] = _wait_message_locked()
            else:
                STATE["status"] = "playing"; STATE["playing"] = True
                STATE["message"] = karaoke_note
            set_command("load", song)
            record_history(song)  # RLock: safe under LOCK; local files skipped
            if pending_strip:
                # Reserve _STRIPPING synchronously under LOCK: the waiter
                # treats "sid not in _STRIPPING" as strip finished, so a
                # gap here would release the hold before stripping starts.
                queue_strip(folder, sid, original, duration, instance)
            if STATE.get("waiting_lyrics") or STATE.get("waiting_strip"):
                if not _start_thread(_waiter_thread, args=(instance,)):
                    # No waiter: play now rather than hold (watchdog is a
                    # backstop, but a song must never sit paused on a
                    # thread-spawn failure).
                    log("waiter thread failed: playing without hold", sid)
                    _clear_wait_locked()
                    STATE["status"] = "playing"; STATE["playing"] = True
                    STATE["message"] = karaoke_note
                    set_command("resume")
        maybe_prefetch()
    except Exception as e:
        if stale(): return
        log("job failed:", e)
        if prefetch:
            return
        with LOCK:
            # Re-check inside LOCK: a newer Play may have reserved its job
            # between the check above and acquiring LOCK, and this stale
            # error must not overwrite the new job's processing state.
            if stale():
                return
            STATE["status"] = "error"; STATE["playing"] = False; STATE["message"] = str(e)[:500]
            STATE["_processing_key"] = None
            _clear_wait_locked()
            STATE["failures"] = STATE.get("failures", 0) + 1
            skip = bool(STATE["queue"]) and STATE["failures"] <= 3
            err_seq = STATE["job_seq"]
        if skip:
            with LOCK: STATE["message"] = str(e)[:500] + " Skipping to next queued song…"
            # Only skip for THIS failure: a newer job/error must not be
            # advanced by a stale timer.
            # Atomic re-check inside advance_queue: checking here then
            # advancing after releasing LOCK let a user's new Play land in
            # between and get cancelled by this stale timer.
            if not _start_thread(lambda: advance_queue(expected_error_seq=err_seq),
                                 delay=3):
                log("could not schedule skip-to-next; queue waits for Next")

def job_key(job):
    return yt_id(job.get("url") or "") or (Path(str(job["local_file"])).name
                                           if job.get("local_file") else None)

def _reserve_job(job):
    """Assign seq/key. Caller MUST hold LOCK. Reserving at pop time (not
    after releasing LOCK) closes the race where two advances popped A then
    B, but B reserved first and A ended up playing after B."""
    STATE["job_seq"] += 1
    job = dict(job); job["_seq"] = STATE["job_seq"]; job["_key"] = job_key(job)
    STATE["_processing_key"] = job["_key"]
    STATE["_processing_karaoke"] = job.get("karaoke", True) is not False
    return job

def delete_song_cache(sid, delay=5):
    """Remove the file once done with it (user request). Favourites keep
    their cache for instant replay; queued/current/in-use songs are kept."""
    if not sid or not safe_sid(sid):
        return
    def _del():
        # Queued/prefetching local songs: resolve their sids outside LOCK
        # (hashing up to 200MB must not block handlers). The old check
        # treated ANY queued local file as keeping EVERY local song, so
        # finished local songs were never deleted while one was queued.
        with LOCK:
            local_names = [Path(str(q["local_file"])).name
                           for q in STATE["queue"] if q.get("local_file")]
            prefetch_names = [k for k in _PREFETCHING
                              if isinstance(k, str) and k.lower().endswith(_AUDIO_EXTS)]
        def _sids(names):
            out = set()
            for name in names:
                p = DATA / "inbox" / name
                if p.is_file():
                    out.add(local_sid(p))
            return out
        queued_local_sids = _sids(local_names) if sid.startswith("local-") else set()
        prefetch_local_sids = _sids(prefetch_names) if sid.startswith("local-") else set()
        with LOCK:
            if sid == (STATE.get("song") or {}).get("id") \
                    and STATE["status"] in ("playing", "paused"): return
            if STATE["status"] == "processing" and sid != STATE.get("_processing_key"):
                _start_thread(_del, delay=10); return
            if sid == STATE.get("_processing_key"): return
            if sid in _STRIPPING or sid in _lyrics_inflight \
                    or sid in _PREFETCHING or sid in prefetch_local_sids:
                _start_thread(_del, delay=20); return
            if sid.startswith("local-") and [Path(str(q["local_file"])).name
                    for q in STATE["queue"] if q.get("local_file")] != local_names:
                _start_thread(_del, delay=5); return  # queue changed: re-resolve
            if sid in queued_local_sids or any(
                    sid == yt_id(q.get("url") or "") for q in STATE["queue"]):
                return
            try: favs = {e["id"] for e in library_public()["favourites"]}
            except Exception: favs = set()
            if sid in favs: return
            with _STREAMS_LOCK:
                if _STREAMS.get(sid):
                    _start_thread(_del, delay=10); return
            folder = DATA / sid
            # Remove the big audio files; keep lyrics/meta (KBs) so a
            # replay gets lyrics instantly instead of re-searching.
            for f in list(folder.glob("original.*")) \
                    + list(folder.glob("instrumental*")) \
                    + list(folder.glob("seg_*")) \
                    + [folder / "mdx_in.raw", folder / "mdx_out.raw"]:
                if f.name in ("lyrics.json", "meta.json", "instrumental.failed.json") \
                        or f.name.endswith(".vtt"):
                    continue
                try:
                    if f.is_dir(): shutil.rmtree(f, ignore_errors=True)
                    else: f.unlink(missing_ok=True)
                except OSError:
                    pass
            shutil.rmtree(folder / "demucs", ignore_errors=True)
        log("removed finished song file", sid)
    _start_thread(_del, delay=delay)


def start_job(job):
    with LOCK:
        old_id = (STATE.get("song") or {}).get("id")
        _clear_wait_locked()  # new Play overrides any hold on the old song
        job = _reserve_job(job)
    if old_id and old_id != job.get("_key"):
        delete_song_cache(old_id)
    if not _start_thread(process_song, args=(job,)):
        with LOCK:
            if STATE["job_seq"] == job["_seq"] and STATE["status"] == "processing":
                STATE["status"] = "error"; STATE["playing"] = False
                STATE["_processing_key"] = None
                STATE["message"] = ("The server could not start preparing that song "
                                    "(out of threads/memory?). Press Play or Next to retry.")
        return False
    return True

def advance_queue(expected_id=None, expected_instance=None, reset_failures=False,
                  expected_error_seq=None):
    nxt = None
    with LOCK:
        old_id = (STATE.get("song") or {}).get("id")  # inside LOCK: no stale read
        if expected_error_seq is not None and \
                (STATE["status"] != "error" or STATE["job_seq"] != expected_error_seq):
            return
        if expected_id and (not STATE["song"] or STATE["song"].get("id") != expected_id):
            return
        if expected_instance is not None and STATE["song"] \
                and STATE["song"].get("instance") != expected_instance:
            return
        if expected_id and STATE["song"]:
            # Duplicate/stale /ended (Funnel retry) for the previous play of
            # the SAME song must not kill the replay seconds in. A real end
            # is near the duration; an early report for a just-started song
            # is not. (Old TV clients send only id; instance is for newer.)
            dur = _clamp_duration(STATE["song"].get("duration"))
            age = mono() - (STATE.get("_song_started_mono") or 0)
            if dur > 30 and age < 25 and now_pos() < min(dur - 10, dur * 0.5):
                log("ignoring stale /ended for", expected_id)
                return
        if expected_id and (STATE.get("waiting_lyrics")
                            or STATE.get("waiting_strip")):
            return  # held paused at the start: /ended cannot be real yet
        if expected_id and STATE["status"] not in ("playing", "paused"):
            return  # stale /ended while processing/idle/error: not ours to advance
        if STATE["status"] == "processing":
            if expected_id: return
            STATE["job_seq"] += 1  # manual Next cancels the processing job
            STATE["_processing_key"] = None
        if reset_failures:
            STATE["failures"] = 0
        _clear_wait_locked()  # Next/ended/idle overrides any hold
        nxt = STATE["queue"].pop(0) if STATE["queue"] else None
        if nxt:
            STATE["status"] = "processing"
            nxt = _reserve_job(nxt)  # seq assigned in pop order, under LOCK
        else:
            # Go idle in the same critical section: the old code released
            # LOCK first, so a Play landing in between was overwritten idle.
            STATE["status"] = "idle"; STATE["playing"] = False; STATE["song"] = None
            STATE["message"] = ""; STATE["_pos_frozen"] = False
            STATE["_processing_key"] = None
            set_command("stop")
    if old_id and (not nxt or old_id != nxt.get("_key")):
        delete_song_cache(old_id)
    if nxt and not _start_thread(process_song, args=(nxt,)):
        with LOCK:
            # Put the song back: it was popped but never started, and a
            # stuck 'processing' state would wedge the queue. A newer Play
            # (different seq) owns the state now, so leave it alone then.
            if STATE["job_seq"] == nxt["_seq"] and STATE["status"] == "processing":
                STATE["queue"].insert(0, nxt)
                STATE["status"] = "error"; STATE["playing"] = False
                STATE["_processing_key"] = None
                STATE["message"] = ("The server could not start the next song "
                                    "(out of threads/memory?). Press Next to retry.")

def _watchdog_tick(tracker, now=None):
    """One watchdog check. If the TV never sends /ended (crash, Funnel drop
    at the exact end, audio element wedged), a song used to sit in
    'playing' forever and the queue never moved. Advance/stop when the
    authoritative position runs past duration+grace, or when the position
    has been frozen (TV not reporting) for WATCHDOG_FROZEN_S. Acts at most
    once a minute per song instance, so a refused advance cannot loop."""
    now = mono() if now is None else now
    action = None
    with LOCK:
        # Backstop for the pause-until-ready hold: even if the waiter
        # thread died, an expired/ready hold releases here.
        if STATE.get("waiting_lyrics") or STATE.get("waiting_strip"):
            _update_wait_locked(now=now)
        song = STATE.get("song")
        if STATE["status"] != "playing" or not STATE["playing"] or not song:
            tracker["frozen_key"] = None
            # A long user pause must not count as "TV stuck": without
            # this, resuming after >180s paused advanced the song at once.
            tracker["tv_key"] = None
            return False
        instance = song.get("instance")
        if tracker.get("acted_instance") == instance and now < tracker.get("retry_at", 0):
            return False
        pos = now_pos()
        dur = _clamp_duration(song.get("duration")) or \
            _clamp_duration((STATE.get("tv") or {}).get("duration"))
        reason = None
        tv = STATE.get("tv") or {}
        tv_pos = _clamp_float(tv.get("position"), 0, 86400, 0)
        tv_fresh = bool(STATE.get("_tv_seen_mono")) and \
            now - STATE["_tv_seen_mono"] <= TV_STALE_S
        if not tv_fresh:
            tracker["tv_key"] = None  # TV gone/returned is not "stuck"
        if dur and pos > dur + WATCHDOG_END_GRACE_S and not (
                tv_fresh and tv_pos < dur - 2):
            # Clock says over, but TV freshly reports well before the end
            # (buffering/seek drift): trust the TV, do not cut the song.
            reason = "position %.1fs past duration %.1fs" % (pos, dur)
        elif tv_fresh and STATE["playing"]:
            # TV alive but its position never moves (wedged audio element):
            # _pos_frozen never sets because reports keep arriving.
            key = (instance, round(tv_pos, 2))
            if tracker.get("tv_key") != key:
                tracker["tv_key"] = key; tracker["tv_since"] = now
            elif now - tracker.get("tv_since", now) >= 180:
                reason = "TV position stuck at %.1fs for 180s" % tv_pos
        elif STATE.get("_pos_frozen"):
            key = (instance, round(_clamp_float(STATE["position"], 0, 86400, 0), 2))
            if tracker.get("frozen_key") != key:
                tracker["frozen_key"] = key
                tracker["frozen_since"] = now
            elif now - tracker.get("frozen_since", now) >= min(WATCHDOG_FROZEN_S, max(60, (dur-pos if dur else WATCHDOG_FROZEN_S) + WATCHDOG_END_GRACE_S)):
                reason = "position frozen for %ds (TV not reporting)" % WATCHDOG_FROZEN_S
        else:
            tracker["frozen_key"] = None
        if not reason:
            return False
        tracker["acted_instance"] = instance
        tracker["retry_at"] = now + 60
        tracker["frozen_key"] = None
        action = (song.get("id"), instance, reason)
    log("watchdog: advancing/stopping", action[0], "-", action[2])
    advance_queue(expected_id=action[0], expected_instance=action[1])
    return True

def _watchdog_loop():
    tracker = {}
    while True:
        time.sleep(WATCHDOG_INTERVAL_S)
        try:
            _watchdog_tick(tracker)
        except Exception as e:
            log("watchdog failed:", e)

# ---------------- HTTP ----------------
_pin_failures = {}  # client ip -> [(mono, sha256(given)[:16]), ...] wrong PINs
_pin_lock = threading.Lock()
_upload_reserved = [0]  # bytes reserved by in-flight uploads (quota race guard)
_upload_lock = threading.Lock()

def safe_sid(sid):
    return sid if sid and sid != 'inbox' and (re.fullmatch(r'[A-Za-z0-9_-]{11}', sid) or re.fullmatch(r'local-[A-Za-z0-9-]+', sid)) else None

class Handler(BaseHTTPRequestHandler):
    # Inactivity timeout: a half-open Funnel connection must not pin a
    # thread + file handle forever. Streaming writes reset it per chunk.
    timeout = 20  # per-recv stall; absolute deadlines below stop trickle
    def log_message(self, *a): pass
    def setup(self):
        super().setup()
        self._headers_done = False
        self._hdr_timer = threading.Timer(HEADER_DEADLINE_S, self._kill_slow_headers)
        self._hdr_timer.daemon = True; self._hdr_timer.start()
    def _kill_slow_headers(self):
        if not self._headers_done:
            try: self.connection.shutdown(socket.SHUT_RDWR)
            except Exception: pass
    def finish(self):
        try: self._hdr_timer.cancel()
        except Exception: pass
        super().finish()
    def parse_request(self):
        # Slowloris: socket timeout resets on every trickled byte, so a
        # 1-byte/19s client held a slot forever. Cap total header time
        # and header count/size via a shrinking socket timeout.
        ok = super().parse_request()
        self._headers_done = True; self._hdr_timer.cancel()
        try: self.connection.settimeout(60)
        except Exception: pass
        if not ok:
            return False
        if len(self.headers.get_all("Host") or []) != 1:
            self.send_error(421, "bad host"); return False
        if len(self.headers) > 64 or sum(len(k) + len(v) for k, v in self.headers.items()) > 65536:
            self.send_error(431, "headers too large"); return False
        if not _host_allowed(self.headers.get("Host", "")):
            # DNS rebinding: hostile name -> this IP. Refuse before routing.
            body = b'{"error": "host not allowed"}'
            try:
                self.wfile.write(b"HTTP/1.1 421 Misdirected Request\r\n"
                                 b"Content-Type: application/json\r\n"
                                 b"X-Content-Type-Options: nosniff\r\n"
                                 b"Content-Length: %d\r\n\r\n" % len(body) + body)
            except Exception: pass
            return False
        return True
    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin == PAGES_ORIGIN or re.fullmatch(r'http://(localhost|127\.0\.0\.1)(:\d+)?', origin or ""):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        elif origin:
            self.send_header("Access-Control-Allow-Origin", PAGES_ORIGIN)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Filename, X-Discoteca-Pin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        # Chrome Private Network Access: only grant when an allowed origin
        # actually asked. Blanket-true let any site probe the LAN server.
        if (origin == PAGES_ORIGIN or re.fullmatch(
                r'http://(localhost|127\.0\.0\.1)(:\d+)?', origin or "")) and \
                (self.headers.get("Access-Control-Request-Private-Network") or "").lower() == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "86400")
    def _send(self, code, body, ctype="application/json", cache="no-store",
              extra_headers=None):
        if isinstance(body, (dict, list)):
            body = _dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self._responded = True
        self.send_response(code)
        # nosniff: an uploaded polyglot must not sniff as HTML on this origin
        # (the fallback controller + its stored PIN live here).
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # State/health must never be served stale by a browser/Funnel cache;
        # lyrics revalidate via ETag instead (see do_GET).
        if cache: self.send_header("Cache-Control", cache)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self._cors()
        self.end_headers()
        if getattr(self, "_head_only", False): return
        try: self.wfile.write(body)
        except OSError: pass
    def do_HEAD(self):
        self._head_only = True
        try: self.do_GET()
        finally: self._head_only = False
    def _guarded(self, fn):
        # Any handler bug used to drop the connection with a traceback, and
        # the UIs reported that as "cannot reach the server" -- the wrong
        # fix-it message. Answer a clean 500 JSON instead (unless a partial
        # response already went out, e.g. mid-audio-stream).
        self._responded = False
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            # Path only, never the query: /audio and the controller link may
            # carry ?pin=, which must not land in the server log.
            log("handler error:", self.command,
                urllib.parse.urlparse(self.path).path, repr(e))
            if not getattr(self, "_responded", False):
                try:
                    self._send(500, {"error": "server error - restart the server on the Chromebook if this repeats"})
                except Exception:
                    pass
    def do_OPTIONS(self): self._send(204, b"")
    def _method_not_allowed(self):
        self._send(405, {"error": "method not allowed"},
                   extra_headers={"Allow": "GET, HEAD, POST, OPTIONS"})
    # BaseHTTPRequestHandler's default 501 is an HTML page with no CORS or
    # nosniff headers; answer like the rest of the API instead.
    do_PUT = do_DELETE = do_PATCH = do_TRACE = do_CONNECT = _method_not_allowed
    def _framing_error(self):
        """Chunked bodies and duplicate Content-Length are not parsed by
        this server: a chunked POST used to read as an empty body and still
        execute e.g. /next. Reject the framing outright."""
        if self.headers.get("Transfer-Encoding"):
            return True
        try:
            return len(self.headers.get_all("Content-Length") or []) > 1
        except Exception:
            return True
    def _json_body(self):
        """Parsed JSON object, {} for an empty body, None for anything
        malformed/oversized/non-object. Malformed used to become {} and
        still execute e.g. /next."""
        if self._framing_error():
            return None
        raw_n = (self.headers.get("Content-Length") or "0").strip()
        if len(raw_n) > 12:
            return None
        try: n = int(raw_n)
        except Exception: return None
        if n < 0 or n > 1024 * 1024: return None
        if not n: return {}
        try:
            # Absolute body deadline: trickled JSON cannot pin the slot.
            deadline = mono() + BODY_DEADLINE_S; chunks = []; got = 0
            while got < n:
                left = deadline - mono()
                if left <= 0: return None
                self.connection.settimeout(max(1.0, min(self.timeout, left)))
                chunk = self.rfile.read1(min(65536, n - got))
                if not chunk: return None
                chunks.append(chunk); got += len(chunk)
            self.connection.settimeout(self.timeout)
            data = json.loads(b"".join(chunks).decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
        except Exception: return None

    def _require_json(self):
        """State-changing POSTs must be application/json. That forces a CORS
        preflight cross-origin, so a random website cannot drive playback
        with a simple text/plain request when no PIN is set. Both UIs send
        JSON for every POST except /upload (raw file body, X-Filename)."""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype == "application/json" or ctype.endswith("+json"):
            return False
        self._send(415, {"error": "expected Content-Type: application/json"})
        return True

    def _given_pin(self, path=""):
        given = self.headers.get("X-Discoteca-Pin", "")
        if not given and (path in ("/", "/index.html", "/controller.html", "/tv", "/tv.html")
                          or path.startswith("/audio/")):
            # ?pin= only where a header cannot go: the audio element, and
            # the documented LAN controller link. Accepting it on every API
            # endpoint put the PIN in URLs (history/logs/referers) for no
            # benefit -- both UIs send the header everywhere else.
            given = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("pin", [""])[0]
        return given or ""
    def _pin_gate(self, path=""):
        if not PIN: return False
        given = self._given_pin(path)
        ip = self.client_address[0] if self.client_address else "?"
        now = mono()
        # Correct PIN first, BEFORE the failure lockout. Behind Funnel every
        # client shares one source IP, so checking the lockout first let a
        # stranger's 10 guesses lock the OWNER out too (repeatable DoS).
        # A guesser still never gets in and still accrues failures below.
        if given and hmac.compare_digest(given.encode("utf-8", "replace"),
                                          PIN.encode("utf-8", "replace")):
            # Bypass, do NOT clear the failures: the TV/controller poll
            # every second with the correct PIN, so clearing here would
            # reset a guesser's counter constantly and un-throttle them.
            return False
        retry = None
        with _pin_lock:
            fails = [(t, h) for t, h in _pin_failures.get(ip, [])
                     if now - t < PIN_WINDOW_S]
            if fails: _pin_failures[ip] = fails
            else: _pin_failures.pop(ip, None)
            if len(fails) >= PIN_MAX_FAILURES:
                retry = max(1, int(PIN_WINDOW_S - (now - fails[0][0])) + 1)
        if retry is not None:
            self._send(429, {"error": "too many wrong PIN attempts; "
                                      "wait %d seconds and try again" % retry},
                       extra_headers={"Retry-After": retry})
            return True
        if given:
            # Count distinct wrong PINs only: a TV retrying one stale PIN
            # must not lock the user out, a guesser tries a new one each time.
            digest = hashlib.sha256(given.encode("utf-8", "replace")).hexdigest()[:16]
            with _pin_lock:
                fails = [(t, h) for t, h in _pin_failures.get(ip, [])
                         if now - t < PIN_WINDOW_S]
                # Cap the list itself: parallel guesses all pass the check
                # above before any appends, so without this the list (and
                # memory) grew with the flood size.
                if digest not in [h for _t, h in fails] and len(fails) < PIN_MAX_FAILURES:
                    fails.append((now, digest))
                _pin_failures[ip] = fails
                if len(_pin_failures) > 4096:  # bound memory under IP churn
                    for old_ip in list(_pin_failures)[:len(_pin_failures) - 4096]:
                        _pin_failures.pop(old_ip, None)
        self._send(401, {"error": "wrong pin" if given else "pin required"})
        return True
    def _tv_report(self, body, _num):
        song = STATE.get("song") or {}
        dur = _clamp_duration(song.get("duration")) or _num(body.get("duration"))
        pos = _num(body.get("position"))
        if dur: pos = min(pos, dur + 5)
        if STATE.get("_pos_frozen") and STATE["playing"]:
            STATE["position"] = pos if pos > 0 else now_pos()
            STATE["position_at"] = mono()
            STATE["_pos_frozen"] = False
            log("TV reporting again: position resumed at %.1fs" % STATE["position"])
        STATE["_tv_seen_mono"] = mono()
        STATE["tv"] = {"position": pos, "duration": dur, "seen_at": time.time()}
    def do_GET(self): self._guarded(self._do_GET)
    def _do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            # Public (no PIN) so start.sh/UIs can identify the server: keep
            # only compat/diagnostic fields. Disk free, queue length, TV age,
            # frozen state and uptime were needless public detail. HEAD must
            # not ping the PO-token provider or refresh deps either.
            head = getattr(self, "_head_only", False)
            return self._send(200, {"ok": True, "service": "la-discoteca",
                                    "version": VERSION, "port": PORT,
                                    "status": STATE["status"],
                                    "deps": dict(STATE["deps"]) if head else deps_cached(),
                                    "pin_required": bool(PIN),
                                    "pot": _pot_at[1] if head else pot_ok()})
        if self._pin_gate(path): return
        if path in ("/", "/index.html", "/controller.html", "/tv", "/tv.html"):
            # Fallback UIs served by the server itself (same origin, so they
            # auto-detect this server): controller at /, TV deck at /tv.
            # Use these when the https Pages UI is blocked by mixed content,
            # or to screenshot/check the DJ deck without GitHub Pages.
            f = ROOT / ("tv.html" if path in ("/tv", "/tv.html") else "controller.html")
            if not f.exists():
                return self._send(500, b"UI missing - reinstall the server files",
                                  "text/plain; charset=utf-8")
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
        if path == "/state":
            return self._send(200, public_state(mutate=not getattr(self, "_head_only", False)))
        if path == "/library":
            return self._send(200, library_public())
        if path == "/search":
            # /search shells out to yt-dlp, so it is the one GET with a real
            # side effect: a random website must not drive it drive-by from
            # the user's browser (img/script tags send no Origin, but modern
            # browsers send Sec-Fetch-Site: cross-site). The Pages controller
            # is cross-site too, but its Origin is the allowed one; the TV
            # and LAN controller are same-origin / send no Sec-Fetch-Site.
            origin = self.headers.get("Origin", "")
            if self.headers.get("Sec-Fetch-Site") == "cross-site" and not (
                    origin == PAGES_ORIGIN
                    or re.fullmatch(r'http://(localhost|127\.0\.0\.1)(:\d+)?', origin or "")):
                return self._send(403, {"error": "cross-site search refused"})
            if getattr(self, "_head_only", False):
                # HEAD must have no side effects: searching shells out to
                # yt-dlp and fills the search cache.
                return self._send(405, {"error": "HEAD not supported for /search"},
                                  extra_headers={"Allow": "GET"})
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            songs, err = search_youtube((q.get("q") or [""])[0],
                                         (q.get("limit") or ["8"])[0])
            if err:
                return self._send(400, {"error": err})
            fav_ids = {e["id"] for e in library_public()["favourites"]}
            for s in songs:
                s["favourite"] = s["id"] in fav_ids
            return self._send(200, {"results": songs})
        if path.startswith("/lyrics/"):
            sid = safe_sid(urllib.parse.unquote(path[8:]))
            if not sid: return self._send(400, {"error": "bad id"})
            f = DATA / sid / "lyrics.json"
            # Fresh none record serves as 200 {lines: []} so the TV stops
            # polling a 404 for three minutes on instrumentals.
            # Open once and fstat the handle: stat-then-read could pair an
            # ETag from one version with the body of its replacement.
            try:
                fh = open(f, "rb")
            except OSError:
                return self._send(404, {"error": "no lyrics"})
            with fh:
                try:
                    st = os.fstat(fh.fileno())
                    body = fh.read(2 * 1024 * 1024 + 1)
                except OSError:
                    return self._send(404, {"error": "no lyrics"})
            if not _valid_lyrics_data(body, allow_none=True):
                return self._send(404, {"error": "no lyrics"})
            # Fill missing transliteration on the fly: lyrics cached
            # before a script was supported (e.g. Gurmukhi) get their
            # pronunciation line without a refetch.
            try:
                _lyr = json.loads(body.decode("utf-8"))
                _changed = False
                for _l in _lyr.get("lines") or []:
                    if isinstance(_l, dict) and _l.get("translation"):
                        _l["translation"] = ""; _changed = True
                    if isinstance(_l, dict) and not STATE.get("show_transliteration", True) \
                            and _l.get("transliteration"):
                        _l["transliteration"] = ""; _changed = True
                    elif isinstance(_l, dict) and STATE.get("show_transliteration", True) \
                            and not _l.get("transliteration") \
                            and isinstance(_l.get("text"), str):
                        _tr = transliterate(_l["text"])
                        if _tr:
                            _l["transliteration"] = _tr[:500]
                            _changed = True
                if _changed:
                    body = _dumps(_lyr).encode("utf-8")
            except Exception:
                _changed = False
            etag = '"%d-%d%s"' % (st.st_size, st.st_mtime_ns,
                                  "-tr%d" % (1 if STATE.get("show_transliteration", True) else 0) if _changed else "")
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self._responded = True
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, no-cache")
                self._cors(); self.end_headers(); return
            return self._send(200, body, "application/json",
                              cache="private, no-cache",
                              extra_headers={"ETag": etag})
        if path.startswith("/audio/"):
            sid = safe_sid(urllib.parse.unquote(path[7:]))
            if not sid: return self._send(400, {"error": "bad id"})
            mode = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("mode", ["karaoke"])[0]
            folder = DATA / sid
            f = None
            if mode == "karaoke":
                f = _instrumental_file(folder)
            elif mode == "prog":
                # Progressive strip splice (stripped prefix + original
                # tail), immutable per segment. Missing prog is a clean
                # 404: silently serving the original here would splice
                # different bytes into a Range request.
                seg_raw = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query).get("seg", [""])[0]
                if re.fullmatch(r"\d{1,3}", seg_raw or ""):
                    p = folder / ("instrumental.prog%d.mp3" % int(seg_raw))
                    try:
                        if p.is_file() and p.stat().st_size >= 2000:
                            f = p
                    except OSError:
                        pass
                if f is None:
                    return self._send(404, {"error": "no audio"})
            if f is None:
                # Karaoke requested but no instrumental (stripping failed /
                # not done yet): play the original instead of 404 silence.
                f = find_original(folder)
            try:
                if not f or not f.is_file() or f.stat().st_size < 2000:
                    return self._send(404, {"error": "no audio"})
            except OSError:
                return self._send(404, {"error": "no audio"})
            with _STREAMS_LOCK:
                _STREAMS[sid] = _STREAMS.get(sid, 0) + 1
            try:
                return self._serve_file(f)
            finally:
                with _STREAMS_LOCK:
                    _STREAMS[sid] = max(0, _STREAMS.get(sid, 1) - 1)
                    if not _STREAMS[sid]: _STREAMS.pop(sid, None)
        return self._send(404, {"error": "not found"})

    def _serve_file(self, f):
        # Open first, fstat the handle, serve from it: stat-then-open could
        # promise the old file's Content-Length/ETag and stream its
        # replacement (instrumental swapped by a re-strip mid-request).
        try:
            fh = open(f, "rb")
            st = os.fstat(fh.fileno())
        except OSError:
            return self._send(404, {"error": "no audio"})
        with fh:
            size = st.st_size
            if size < 2000:
                return self._send(404, {"error": "no audio"})
            ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
            etag = '"%d-%d"' % (size, int(st.st_mtime_ns))
            # Replays of a cached song should not re-download a ~40MB WAV over
            # Funnel. private: the URL may carry the PIN. NOTE audio_url still
            # carries &v=<instance> for the not-yet-pushed TV UI key; dropping
            # that (instance moves into the UI key) must ship with the Pages push.
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self._responded = True
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, max-age=86400")
                self._cors(); self.end_headers(); return
            rng = self.headers.get("Range", "")
            if rng and self.headers.get("If-Range") not in (None, etag):
                rng = ""  # file changed since the partial download: send it whole
            m = re.fullmatch(r'bytes=(\d*)-(\d*)', rng.strip())
            start, end, code = 0, size - 1, 200
            if m and (m.group(1) or m.group(2)):
                # Bound digit counts before int(): a Range header with 100k
                # digits must not crash/hang the handler. >18 digits is beyond
                # any file here, so clamp semantically instead of converting.
                if len(m.group(1)) > 18:
                    start, end = size, size - 1  # unsatisfiable -> 416 below
                elif m.group(1):
                    start = int(m.group(1))
                    end = size - 1 if not m.group(2) or len(m.group(2)) > 18 else int(m.group(2))
                elif len(m.group(2)) > 18:  # suffix longer than the file: whole file
                    start, end = 0, size - 1
                else:  # suffix range: last N bytes
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1); code = 206
                if start > end or start >= size:
                    self.send_response(416)
                    self._responded = True
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers(); return
            self.send_response(code)
            self._responded = True
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("Content-Length", str(end - start + 1))
            self._cors()
            if code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            if getattr(self, "_head_only", False): return
            fh.seek(start); remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk: break
                try: self.wfile.write(chunk)
                except OSError: return
                remaining -= len(chunk)

    def _handle_upload(self):
        # Raw file body (no JSON content-type: the controller sends the File
        # itself). The custom X-Filename header is required, which forces a
        # CORS preflight cross-origin like the JSON rule does for POSTs.
        raw_name = self.headers.get("X-Filename")
        if not raw_name:
            return self._send(400, {"error": "missing X-Filename header"})
        name = Path(urllib.parse.unquote(raw_name)).name
        name = re.sub(r'[\x00-\x1f\x7f]', '', name).strip().lstrip('.')
        suffix = Path(name).suffix.lower()
        if suffix not in (".mp3", ".m4a", ".wav", ".opus", ".webm", ".ogg", ".flac"):
            return self._send(400, {"error": "audio files only (.mp3/.m4a/.wav/.opus/.ogg/.flac/.webm)"})
        stem = Path(name).stem.strip() or "upload"
        # Cap by BYTES, not chars: 120 multibyte chars can exceed the
        # filesystem's 255-byte name limit and crash the upload open().
        stem = stem.encode("utf-8")[:120 - len(suffix)].decode("utf-8", "ignore").rstrip() or "upload"
        name = stem + suffix
        raw_n = (self.headers.get("Content-Length") or "0").strip()
        if len(raw_n) > 12:
            return self._send(413, {"error": "file too large"})
        try: n = int(raw_n)
        except Exception: n = 0
        if n <= 0:
            return self._send(400, {"error": "empty upload"})
        if n > UPLOAD_MAX_BYTES:
            return self._send(413, {"error": "file too large (limit %d MB)"
                                             % (UPLOAD_MAX_BYTES // (1024 * 1024))})
        inbox = DATA / "inbox"; inbox.mkdir(exist_ok=True)
        # Disk + inbox quota, reserved under a lock so concurrent uploads
        # cannot each pass the check and together fill the disk. The inbox
        # is staging: without a quota, repeated uploads (never played, so
        # never copied out) grew it without bound between weekly cleanups.
        with _upload_lock:
            inbox_files = []  # (mtime, size, path) of completed uploads
            inbox_bytes = 0
            try:
                for f in inbox.iterdir():
                    try:
                        if f.name.startswith(".upload-") and f.name.endswith(".tmp"):
                            # In-flight uploads are covered by the reservation
                            # below, so counting the partial file too would
                            # double-charge concurrent uploads. Abandoned
                            # partials (server killed mid-upload) go here.
                            if time.time() - f.lstat().st_mtime > 3600:
                                f.unlink(missing_ok=True)
                            continue
                        if f.is_file() and not f.is_symlink():
                            st = f.stat()
                            inbox_files.append((st.st_mtime, st.st_size, f))
                            inbox_bytes += st.st_size
                    except OSError:
                        pass
            except OSError:
                pass
            if inbox_bytes + _upload_reserved[0] + n > INBOX_MAX_BYTES:
                # Make room from abandoned staging files instead of wedging
                # uploads until the 7-day cleanup: oldest unqueued uploads
                # over a day old go first. (There is no UI to delete an
                # unqueued upload, so refusing here left no recovery.)
                with LOCK:
                    queued_names = {Path(str(q.get("local_file") or "")).name
                                    for q in STATE["queue"]}
                    for mtime, size, f in sorted(inbox_files):
                        if inbox_bytes + _upload_reserved[0] + n <= INBOX_MAX_BYTES:
                            break
                        if f.name in queued_names or time.time() - mtime < 86400:
                            continue
                        try:
                            f.unlink(); inbox_bytes -= size
                            log("inbox quota: removed abandoned upload", f.name)
                        except OSError:
                            pass
            if inbox_bytes + _upload_reserved[0] + n > INBOX_MAX_BYTES:
                return self._send(413, {"error": "upload inbox is full; play queued "
                                                 "uploads first, then retry"})
            try:
                free = shutil.disk_usage(DATA).free
            except Exception:
                free = None
            if free is not None and free < n + UPLOAD_DISK_RESERVE_BYTES:
                return self._send(507, {"error": "server disk is nearly full "
                                                 "(%d MB free); free some space, then retry"
                                                 % (free // (1024 * 1024))})
            _upload_reserved[0] += n
        tmp = None
        try:
            # Write to a partial-upload temp name, publish by hard-link only
            # once complete and validated: a server killed mid-upload used
            # to leave a truncated file under the final name, indistinguish-
            # able from a complete upload and holding inbox quota for a week.
            fh = None
            for _ in range(50):
                tmp = inbox / (".upload-%d-%d-%d%s.tmp" % (os.getpid(),
                               threading.get_ident(), time.time_ns(), suffix))
                try:
                    fh = open(tmp, "xb"); break
                except FileExistsError:
                    continue
            if fh is None:
                return self._send(500, {"error": "could not store upload, try again"})
            remaining = n
            # Overall deadline, not just per-read socket timeout: a trickle
            # upload (1 byte per timeout window) otherwise holds its inbox
            # quota reservation and thread indefinitely.
            deadline = mono() + max(180, min(900, n // (256 * 1024)))
            try:
                with fh:
                    while remaining > 0:
                        if mono() > deadline:
                            raise OSError("upload too slow")
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk: break
                        fh.write(chunk); remaining -= len(chunk)
            except OSError:
                tmp.unlink(missing_ok=True)
                return self._send(400, {"error": "upload incomplete - connection dropped, try again"})
            if remaining > 0:
                tmp.unlink(missing_ok=True)
                return self._send(400, {"error": "upload incomplete - connection dropped, try again"})
            # Validate now, while the user is still looking at the upload:
            # a renamed text file / truncated download used to be accepted,
            # queued, and only fail when its turn came.
            if not valid_audio(tmp, write_marker=False):
                tmp.unlink(missing_ok=True)
                return self._send(400, {"error": "That file does not look like playable "
                                                 "audio. Upload a complete "
                                                 ".mp3/.m4a/.wav/.opus/.ogg/.flac file."})
            # Publish without overwriting: os.link fails if the name exists,
            # so two same-name uploads cannot truncate each other.
            dest = inbox / name
            for _ in range(50):
                try:
                    os.link(tmp, dest); break
                except FileExistsError:
                    dest = inbox / ("%s-%d%s" % (Path(name).stem, time.time_ns(), suffix))
                except OSError:
                    if not dest.exists():
                        os.replace(tmp, dest); tmp = None; break
                    dest = inbox / ("%s-%d%s" % (Path(name).stem, time.time_ns(), suffix))
            else:
                tmp.unlink(missing_ok=True)
                return self._send(500, {"error": "could not store upload, try again"})
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            return self._send(200, {"ok": True, "local_file": str(dest),
                                    "name": dest.name})
        finally:
            with _upload_lock:
                _upload_reserved[0] = max(0, _upload_reserved[0] - n)

    def do_POST(self): self._guarded(self._do_POST)
    def _do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if self._pin_gate(path): return
        if self._framing_error():
            return self._send(400, {"error": "unsupported request framing "
                                             "(chunked/duplicate Content-Length)"})
        if path == "/upload":
            return self._handle_upload()
        if self._require_json(): return
        body = self._json_body()
        if body is None:
            return self._send(400, {"error": "invalid JSON body"})
        def make_job():
            url = body.get("url") if isinstance(body.get("url"), str) else None
            local_file = body.get("local_file") if isinstance(body.get("local_file"), str) else None
            return {"url": url if url and len(url) <= 2048 else None,
                    "local_file": local_file if local_file and len(local_file) <= 512 else None,
                    "karaoke": body.get("karaoke", True) is not False,
                    "title": _truncate(body.get("title"), TITLE_MAX) or None}
        def job_error(job):
            if job["url"] and not yt_id(job["url"]):
                return yt_reject_reason(job["url"]) or "That does not look like a YouTube link."
            if not job["url"] and not job["local_file"]:
                return "Paste a YouTube link first."
            return None
        if path == "/playlist":
            # Expansion shells out to yt-dlp: never hold LOCK across it, or
            # /state polls from TV+controller freeze for up to a minute.
            pl_url = body.get("url") if isinstance(body.get("url"), str) else ""
            songs, pl_title, err = expand_playlist(pl_url[:2048])
            pl_title = _truncate(pl_title, TITLE_MAX)
            if err:
                return self._send(400, {"error": err})
            karaoke = body.get("karaoke", True) is not False
            play_first = body.get("play_first") is True
            added = skipped = 0
            with LOCK:
                queued_ids = {yt_id(q.get("url") or "") for q in STATE["queue"]}
                if STATE.get("_processing_key"):
                    queued_ids.add(STATE["_processing_key"])
                current_id = (STATE.get("song") or {}).get("id")
                jobs = []
                for s in songs:
                    if s["id"] in queued_ids or (s["id"] == current_id and not play_first):
                        skipped += 1; continue
                    capacity = QUEUE_MAX - len(STATE["queue"]) + (1 if play_first else 0)
                    if len(jobs) >= capacity:
                        skipped += 1; continue
                    jobs.append({"url": s["url"], "local_file": None,
                                 "karaoke": karaoke, "title": s["title"]})
                    queued_ids.add(s["id"])
                if play_first and jobs:
                    first, rest = jobs[0], jobs[1:]
                    for job in rest:
                        _qid[0] += 1; job["qid"] = "q%d-%d" % (int(time.time()), _qid[0])
                        STATE["queue"].append(job)
                    added = len(jobs)
                    STATE["status"] = "processing"; STATE["message"] = "Preparing…"
                    STATE["failures"] = 0
                    start_job(first)
                else:
                    for job in jobs:
                        _qid[0] += 1; job["qid"] = "q%d-%d" % (int(time.time()), _qid[0])
                        STATE["queue"].append(job)
                    added = len(jobs)
                    if added and STATE["status"] in ("idle", "error"):
                        advance_queue(reset_failures=True)
                    elif added:
                        maybe_prefetch()  # prepare head while current plays
                state = public_state()
            state.update({"added": added, "skipped": skipped,
                          "playlist_title": pl_title,
                          "message": ("Added %d song%s%s." % (
                              added, "" if added == 1 else "s",
                              (" (%d skipped: already queued, unavailable, or queue full)" % skipped)
                              if skipped else "")) if added else
                              "Nothing added — those songs are already queued or the queue is full."})
            return self._send(200, state)
        # Decide under LOCK, send after releasing it: an error response
        # written to a slow/stalled client used to hold LOCK for up to the
        # 60s socket timeout, freezing /state, tv-report and the watchdog.
        code, payload = 200, None
        with LOCK:
            if path == "/play":
                job = make_job()
                err = job_error(job)
                if err:
                    code, payload = 400, {"error": err}
                # Funnel retry of a Play whose response was lost: same song
                # already processing must not restart the pipeline.
                # ...but only if the karaoke choice matches too: toggling
                # Karaoke and pressing Play again must not be swallowed.
                elif STATE["status"] == "processing" and job_key(job) \
                        and job_key(job) == STATE.get("_processing_key") \
                        and job["karaoke"] == STATE.get("_processing_karaoke", True):
                    pass
                else:
                    STATE["status"] = "processing"; STATE["message"] = "Preparing…"; STATE["failures"] = 0
                    start_job(job)  # synchronous seq assignment: order is request order
            elif path == "/queue":
                job = make_job()
                err = job_error(job)
                if err:
                    code, payload = 400, {"error": err}
                elif len(STATE["queue"]) >= QUEUE_MAX:
                    code, payload = 400, {"error": "Queue is full (%d songs)." % QUEUE_MAX}
                else:
                    if job_key(job) and (
                            job_key(job) == STATE.get("_processing_key")
                            or (STATE["status"] in ("playing", "paused")
                                and job_key(job) == (STATE.get("song") or {}).get("id"))
                            or (STATE["queue"] and job_key(STATE["queue"][-1]) == job_key(job)
                                and job["karaoke"] == (STATE["queue"][-1].get("karaoke", True) is not False))):
                        pass  # double-tap / lost-response retry: ignore duplicate
                    else:
                        _qid[0] += 1; job["qid"] = "q%d-%d" % (int(time.time()), _qid[0])
                        STATE["queue"].append(job)
                    if not (STATE.get("waiting_lyrics")
                            or STATE.get("waiting_strip")):
                        STATE["message"] = ""
                    # Error state keeps the old song in STATE; queueing then must
                    # still start, not sit waiting for a Next that may never come.
                    if STATE["status"] in ("idle", "error"):
                        advance_queue(reset_failures=True)
                    else:
                        maybe_prefetch()
            elif path in ("/queue-remove", "/queue-clear"):
                removed = []
                if path == "/queue-clear":
                    removed, STATE["queue"] = STATE["queue"], []
                else:
                    qid = body.get("qid")
                    if isinstance(qid, str) and qid:
                        removed = [q for q in STATE["queue"] if q.get("qid") == qid]
                        STATE["queue"] = [q for q in STATE["queue"]
                                          if q.get("qid") != qid]
                    else:  # old clients; index must be a real int, not true/1.9
                        idx = body.get("index")
                        if isinstance(idx, int) and not isinstance(idx, bool) \
                                and 0 <= idx < len(STATE["queue"]):
                            removed = [STATE["queue"].pop(idx)]
                if removed:
                    # Removing the prefetched head must cancel its download/
                    # strip, not let it hold JOB_LOCK ahead of the new head.
                    if any(job_key(q) in _PREFETCHING for q in removed):
                        _prefetch_gen[0] += 1
                    for q in removed:
                        vid = yt_id(q.get("url") or "")
                        if vid:
                            delete_song_cache(vid)
                    maybe_prefetch()
            elif path == "/pause":
                if STATE["song"] and (STATE.get("waiting_lyrics")
                                      or STATE.get("waiting_strip")):
                    # User pause overrides the hold: stay paused, do not
                    # auto-start when lyrics/strip land.
                    _clear_wait_locked()
                    STATE["playing"] = False; STATE["status"] = "paused"
                    STATE["message"] = ""; set_command("pause")
                # No-op pause must not overwrite a load/seek in the command slot.
                elif STATE["song"] and STATE["status"] == "playing":
                    STATE["position"] = now_pos(); STATE["position_at"] = mono()
                    STATE["_pos_frozen"] = False
                    STATE["playing"] = False; STATE["status"] = "paused"; set_command("pause")
            elif path == "/resume":
                if STATE["song"] and STATE["status"] == "paused":
                    # User resume overrides the hold: play now, strip/lyrics
                    # continue in background and swap/arrive when ready.
                    if STATE.get("waiting_lyrics") or STATE.get("waiting_strip"):
                        release_message = STATE.get("_wait_release_message") or ""
                        _clear_wait_locked()
                        if (STATE.get("message") or "").startswith(
                                ("Waiting", "Stripping vocals")):
                            STATE["message"] = release_message
                    STATE["position_at"] = mono(); STATE["playing"] = True
                    STATE["_pos_frozen"] = _tv_stale()
                    STATE["_song_started_mono"] = mono()
                    STATE["status"] = "playing"; set_command("resume")
            elif path == "/seek":
                _pos = body.get("position")
                if isinstance(_pos, bool) or not isinstance(_pos, (int, float)):
                    code, payload = 400, {"error": "seek needs a numeric position."}
                else:
                    apply_seek(_clamp_float(_pos, 0, 86400, 0))
            elif path == "/volume":
                _old = STATE["volume"]
                STATE["volume"] = _clamp_float(body.get("volume"), 0, 1, _old)
                set_command("volume", STATE["volume"])
                if abs(STATE["volume"] - _old) > 0.001:
                    persist_settings()
            elif path == "/strip-provider":
                prov = body.get("provider")
                if prov not in STRIP_PROVIDERS:
                    code, payload = 400, {"error": "provider must be auto, mvsep or freeai."}
                else:
                    STATE["strip_provider"] = prov
                    persist_settings()
                    log("strip provider set to %s" % prov)
            elif path == "/transliteration":
                if not isinstance(body.get("enabled"), bool):
                    code, payload = 400, {"error": "enabled must be true or false."}
                else:
                    STATE["show_transliteration"] = body["enabled"]
                    persist_settings()
            elif path == "/lyrics-offset":
                if body.get("reset") is True:
                    STATE["lyrics_offset"] = 0
                elif "delta" in body:
                    STATE["lyrics_offset"] = _clamp_float(
                        STATE["lyrics_offset"] + _clamp_float(body.get("delta"), -10, 10, 0),
                        -10, 10, STATE["lyrics_offset"])
                else:
                    STATE["lyrics_offset"] = _clamp_float(
                        body.get("offset"), -10, 10, STATE["lyrics_offset"])
                # Snap to 0.1s: float dust (0.30000004) must not persist/show.
                STATE["lyrics_offset"] = round(STATE["lyrics_offset"] * 10) / 10
                set_command("lyrics-offset", STATE["lyrics_offset"])
                persist_settings()
            elif path == "/favourite":
                entry = _clean_entry(body)
                want = body.get("favourite")
                if not entry:
                    code, payload = 400, {"error": "That song cannot be favourited (no valid YouTube id)."}
                elif want is not None and not isinstance(want, bool):
                    # "false" the string is truthy: never guess the intent.
                    code, payload = 400, {"error": "favourite must be true or false."}
                else:
                    existing = [e for e in _LIBRARY["favourites"]
                                if isinstance(e, dict) and e.get("id") == entry["id"]]
                    if want is None:
                        want = not existing  # toggle
                    if want and not existing:
                        if len(_LIBRARY["favourites"]) >= FAVOURITES_MAX:
                            code, payload = 400, {"error": "Favourites is full (%d). Remove one first." % FAVOURITES_MAX}
                        else:
                            _LIBRARY["favourites"].insert(0, entry)
                            _save_library()
                    elif not want:
                        _LIBRARY["favourites"] = [e for e in _LIBRARY["favourites"]
                                                  if not (isinstance(e, dict) and e.get("id") == entry["id"])]
                        _save_library()
                    else:
                        _save_library()
                # fall through: response is public_state; UI refetches /library
            elif path == "/history-clear":
                _LIBRARY["history"] = []
                _save_library()
            elif path == "/next":
                advance_queue(reset_failures=True)
            elif path == "/ended":
                # A malformed /ended must be a no-op, never a manual Next:
                # id missing/non-string used to advance unconditionally, and
                # instance=true matched instance 1.
                inst = body.get("instance")
                if isinstance(body.get("id"), str) and body["id"] and (
                        inst is None or (isinstance(inst, int)
                                         and not isinstance(inst, bool))):
                    advance_queue(body["id"], inst)
            elif path == "/tv-report":
                def _num(v):
                    return _clamp_float(v, 0, 86400, 0)
                # Stale TV tab reporting the previous song must not unfreeze/
                # re-anchor the current one. Old clients send no id: accept.
                _song = STATE.get("song") or {}
                if isinstance(body.get("id"), str) and body["id"] and \
                        _song.get("id") and body["id"] != _song.get("id"):
                    pass  # ignore stale report entirely
                elif isinstance(body.get("instance"), int) and \
                        not isinstance(body.get("instance"), bool) and \
                        _song.get("instance") is not None and \
                        body["instance"] != _song.get("instance"):
                    pass
                else:
                    self._tv_report(body, _num)
                    pass
            else:
                code, payload = 404, {"error": "not found"}
            if payload is None:
                payload = public_state()
        return self._send(code, payload)

class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Default backlog is 5: TV poll + report + health + controller poll +
    # audio range requests arriving together could get connection-refused.
    request_queue_size = 64
    # ThreadingHTTPServer spawns a thread per connection with no cap: a
    # flood of half-open/slow connections (Funnel is public) could exhaust
    # threads/memory/FDs. 64 is far above TV+controller+audio ranges.
    MAX_CONNECTIONS = 64

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # Answer 503 rather than just closing: closing with the request
            # unread RSTs the client, which UIs report as "unreachable".
            try:
                body = b'{"error": "server busy, retry in a few seconds"}'
                request.settimeout(2)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Type: application/json\r\n"
                                b"X-Content-Type-Options: nosniff\r\n"
                                b"Retry-After: 2\r\n"
                                b"Content-Length: %d\r\n\r\n" % len(body) + body)
                request.shutdown(socket.SHUT_WR)
            except Exception:
                pass
            try:
                request.close()
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

if __name__ == "__main__":
    # Bind FIRST: a second copy started by mistake used to run cache
    # cleanup (evicting songs, deleting old inbox files) against the live
    # server's data before discovering the port was taken.
    try:
        server = Server(("0.0.0.0", PORT), Handler)
    except OSError as e:
        log("FATAL: cannot bind port %d (%s). Another copy already running? "
            "pkill -f server/server.py then retry." % (PORT, e)); sys.exit(1)
    cleanup_cache(startup=True)
    if not _start_thread(_watchdog_loop):
        log("WARNING: watchdog thread did not start; a song whose TV never "
            "reports /ended will not auto-advance")
    if PIN and any(ord(c) > 127 or ord(c) < 32 for c in PIN):
        # Browsers cannot send non-Latin-1 header values, so such a PIN can
        # never be presented by the UIs -- warn instead of locking everyone
        # out silently. (The PIN itself is never logged.)
        log("WARNING: the configured PIN contains characters a browser header "
            "cannot send; the UIs may never be able to present it. "
            "Use plain ASCII letters/digits/symbols.")
    log("La Discoteca v%s on http://0.0.0.0:%d deps=%s pin=%s pot=%s" %
        (VERSION, PORT, STATE["deps"], "on" if PIN else "OFF (funnel is public!)", pot_ok()))
    def _shutdown(signum, _frame):
        log("signal %d: shutting down" % signum)
        _shutting_down.set()
        terminate_active_procs()
        _start_thread(server.shutdown)
    for _sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
        if _sig is not None:
            try:
                signal.signal(_sig, _shutdown)
            except Exception:
                pass
    try:
        server.serve_forever()
    finally:
        server.server_close()
        # Give children a grace period, then force-kill any survivors so a
        # restart never runs two Demucs/yt-dlp pipelines at once.
        terminate_active_procs()
        _deadline = mono() + 3
        while mono() < _deadline:
            with _active_procs_lock:
                if not _active_procs:
                    break
            time.sleep(0.1)
        terminate_active_procs(signal.SIGKILL)
