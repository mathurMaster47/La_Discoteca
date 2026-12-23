# 🪩 La Discoteca v1.1.0

Karaoke: **TV = display + speaker**, **tablet/phone/laptop = controller**,
**Chromebook (or Raspberry Pi 5 4GB) = server** that does the processing.

## Architecture — what runs where

```
GitHub Pages (static UI only, no processing)
  https://mathurmaster47.github.io/La_Discoteca/              <- TV screen (docs/index.html)
  https://mathurmaster47.github.io/La_Discoteca/controller.html <- controller (docs/controller.html)
        |  fetch http://<server-ip>:8765/state, /health, /play, ...
        v
Chromebook / Pi server (server/server.py, port 8765) — all the real work
        |- yt-dlp    -> audio
        |- Demucs    -> instrumental, cached by video id
        |- LRCLIB / transcript / Whisper -> lyrics
        |- GET /     -> fallback controller (same file as docs/controller.html)
        ^
        |  iframe to the Pages TV screen above; Back (461) exits
TV app .ipk (tv-app/, com.mmaster54.ladiscoteca) — just a wrapper, no UI of its own
```

| Piece | Runs on | Job |
|---|---|---|
| `docs/index.html` | GitHub Pages, shown in the TV iframe | TV screen: lyrics, discs, audio playback |
| `docs/controller.html` | GitHub Pages, tablet/phone/laptop browser | Pick songs, play/pause/seek/volume/queue |
| `server/server.py` | Chromebook (Crostini) or Pi, same Wi-Fi as TV | yt-dlp, Demucs, lyrics, state, `/health`, fallback controller |
| `tv-app/` | LG TV (webOS 5) as an installed `.ipk` | Full-screen iframe to Pages + loading/error screen + Back to exit |

Updating the UI = push to GitHub; the TV picks it up next launch, no `.ipk`
reinstall. The server is never on GitHub Pages — Pages only serves static
files, it cannot run yt-dlp/Demucs.

### Server address (no built-in placeholder)

There is **no default server IP** in the UI. If none is set, the TV and the
controller show a setup screen instead of silently trying a wrong address.
The address is resolved in this order:

1. `?server=http://<server-ip>:8765` in the page URL (saved for next time),
2. the address saved in the settings UI (`localStorage`, key
   `ladiscoteca_server`) — TV: press **OK**; controller: "Server address" box,
3. controller only: if it was served by the server itself, its own origin.

Both screens poll `GET /health` every 3 seconds and show
**Connected**, **Connection refused / blocked**, or **No server set** at all
times.

### ⚠️ Mixed content — read this before debugging

GitHub Pages is **https**. The home server is **http** on your LAN. Browsers
may block an https page from calling an http LAN address ("mixed content",
and Chrome's Private Network Access rules on top). The server sends CORS
headers for `https://mathurmaster47.github.io` (including
`Access-Control-Allow-Private-Network: true`), which helps where the browser
allows the request at all — but CORS cannot override a mixed-content block.

Honest expectations, untested on the real devices until tried:

- **TV (webOS iframe → Pages → http server):** webOS web apps are often more
  permissive than a desktop browser, so this may just work. Not guaranteed.
- **Tablet/phone controller from Pages:** a normal browser is the most likely
  place to hit the block. If the status says "Connection refused / blocked"
  while `/health` works when opened directly, that is probably mixed content.
- **Fallback that always avoids the problem:** the server serves the same
  controller itself over http — open `http://<server-ip>:8765/` on the
  tablet. Same origin, no CORS, no mixed content. This is the reliable
  controller route; the Pages controller is a convenience.
- A real fix would be https on the LAN server (self-signed certs bring their
  own TV/tablet trust prompts), which is out of scope for now.

## Enabling GitHub Pages (one-time, needs the repo pushed first)

1. Push this repo to GitHub (`mathurMaster47/La_Discoteca`) — **pushing needs
   explicit approval; nothing here is pushed automatically.**
2. On GitHub: repo **Settings → Pages**.
3. Source: **Deploy from a branch**, branch **`main`**, folder **`/docs`**.
4. Save, wait a minute, then open
   `https://mathurmaster47.github.io/La_Discoteca/` — you should get the TV
   screen with the setup panel (no server set yet), and
   `.../controller.html` for the controller.

## Connection refused? Check in this order

Change one thing at a time; each step tells you which link is broken.

1. **Server running?** On the Chromebook/Pi: `python3 server.py` and leave it
   running. It prints its port and which deps it found.
2. **Health from another device:** on a phone/tablet on the same Wi-Fi open
   `http://<server-ip>:8765/health` — expect `{"ok": true, ...}`. If this
   fails, the TV/controller cannot work either; stay on steps 3–4.
3. **Right IP?** Use the Chromebook's **Wi-Fi IP** (ChromeOS Settings →
   Network → Wi-Fi → IP address), or the Pi's LAN IP (`hostname -I` on the
   Pi). Never the address from `hostname -I` *inside* ChromeOS Linux — that
   is the container NAT address and nothing on your Wi-Fi can reach it.
   The Wi-Fi IP can change when the Chromebook reconnects; recheck it.
4. **ChromeOS port forwarding:** Settings → Linux → Port forwarding — port
   **8765** must be forwarded and on. If it is already listed but devices
   still get connection refused (common after the Linux environment
   restarts), **remove the forward and re-add it**, then retry step 2.
5. **Address saved in the UI:** TV press **OK**, controller check the
   "Server address" box. It must be exactly `http://<that-ip>:8765` — no old
   address left over from a previous session.
6. **Health works in a browser but the Pages UI still says blocked?** That is
   the mixed-content case above: use `http://<server-ip>:8765/` as the
   controller, and check whether the TV iframe route works on the real TV.

## Server setup (Chromebook or Pi)

```bash
cd la-discoteca/server
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt   # CPU-only torch on a Chromebook, see below
python3 server.py                 # http://<server-ip>:8765  (health: /health)
```

- Chromebook/Crostini: install the **CPU** build of torch or pip will pull
  gigabytes of CUDA libraries. Check disk space first. Then do the ChromeOS
  port-forwarding step above or the TV/tablet cannot reach port 8765.
- Pi: `sudo apt install -y python3-pip ffmpeg` first; give the Pi a
  static/reserved IP in the router so the saved address never changes.
- Without yt-dlp/Demucs the server still serves UI/state/health and reports
  exactly what is missing; use **＋ File** upload (non-karaoke) to test
  playback end-to-end.
- Environment knobs: `PORT` (default 8765), `DEMUCS_MODEL`, `WHISPER_MODEL`
  (tiny/base), `LA_DISCOTECA_DATA` (cache folder).

## TV app install (LG webOS 5, v1.1.0 iframe wrapper)

```bash
cd la-discoteca
unzip -o la-discoteca-tv-v1.1.0.zip
ares-package tv-app
ls *.ipk
ares-install --device mathur2 com.mmaster54.ladiscoteca_1.1.0_all.ipk
ares-launch --device mathur2 com.mmaster54.ladiscoteca
```

The `.ipk` only opens `https://mathurmaster47.github.io/La_Discoteca/` in a
full-screen iframe, so **Pages must be enabled first** or you get the
"Could not reach…" screen (OK retries, Back exits). First launch: the Pages
TV screen shows the setup panel — press **OK**, type
`http://<server-ip>:8765`, Enter to save. It is stored on the TV
(localStorage for the Pages origin). Back (461) exits the app.
Remove: `ares-install --device mathur2 --remove com.mmaster54.ladiscoteca`

## Controller

- Pages: `https://mathurmaster47.github.io/La_Discoteca/controller.html`
  (set the server address once, or add `?server=http://<server-ip>:8765`).
- Fallback (recommended if blocked): `http://<server-ip>:8765/` — served by
  the server itself, address filled in automatically.
- `docs/controller.html` and `server/controller.html` are identical copies;
  edit one, copy it over the other.

Paste a link, choose karaoke on/off, **Play** or **＋ Queue**. Controls:
play/pause/resume/seek/volume/next, local audio upload for testing.

## Features

- Paste a YouTube link in any language; karaoke mode strips vocals with
  Demucs (`htdemucs`, two-stems, segmented for low RAM, one song at a time,
  cached by video id). Non-karaoke mode plays the original extracted audio.
- Lyrics: LRCLIB synced → LRCLIB plain → YouTube transcript → Whisper
  tiny/base; original + Devanagari→Roman transliteration + translation
  (free MyMemory endpoint, no key; override with `TRANSLATE_URL`, disable
  with `LA_DISCOTECA_NO_TRANSLATE=1`).
- Synced line highlighting when timestamps exist; otherwise auto-scroll plus
  TV remote ▲▼ manual scroll. Optional queue that never interrupts the song.
- TV: two spinning disco discs, smooth lyric animation, Back (461) exits,
  OK opens server settings, live Connected/refused status.

## API

`GET /health`, `GET /state`, `GET /` + `GET /controller.html` (fallback
controller), `GET /audio/<id>?mode=karaoke|original`, `GET /lyrics/<id>`,
`POST /play /pause /resume /seek /volume /queue /next /ended /upload /tv-report`.
CORS: reflects `https://mathurmaster47.github.io` (and localhost), allows
private-network preflights.

## Known limits

- Mixed content (above) may block the Pages UI from reaching the http LAN
  server, especially the controller in a normal browser. Fallback controller
  on the server itself avoids it.
- YouTube extraction is via yt-dlp for personal use; YouTube may
  block/throttle, Premium does not provide a download API. Home IPs work far
  better than cloud IPs.
- Processing time: Demucs ≈ 1–3× song length first play; cached after that.
- Lyrics quality depends on LRCLIB coverage; Whisper/transcript fallback is
  approximate. Translation uses a free rate-limited endpoint.
- TV UI targets Chromium 68 (webOS 5): no optional chaining/nullish
  coalescing; audio autoplay, virtual keyboard, iframe focus and the
  Pages→LAN call must be confirmed on the real TV.
- One song processed at a time (low RAM); queue waits its turn.
