# 🪩 La Discoteca v1.4.7

Karaoke: **TV = display + speaker**, **tablet/phone/laptop = controller**,
**Chromebook (or Raspberry Pi 5 4GB) = server** that does the processing.

## ▶ Start / restart (foolproof) — Chromebook + Tailscale Funnel

**This is the current way to run it** (server on port **8080**, reached over
HTTPS via Funnel — the older 8765/LAN instructions further down are the
fallback history, not the main route).

One command, on the Chromebook, in the Linux terminal:

```bash
cd ~/tv/La_Discoteca/La_Discoteca
./start.sh            # start whatever is missing, verify everything
./start.sh restart    # force-restart server + PO-token provider, then verify
./start.sh check      # report only, start nothing
```

`start.sh` is **idempotent — safe to re-run any time**. It checks each piece,
starts only what's missing (in tmux sessions `discoteca` and `pot`, so they
survive closing the terminal/SSH), waits for real health answers, and prints
the final URLs. Exit codes: `0` all up · `2` server+Funnel up but PO-token
provider missing/down (downloads may 403) · `1` server or Funnel down. Every
failure prints the exact fix; it never kills unknown processes and never
signs in to anything for you.

What it brings up, in order:

1. **PO-token provider** (Brainicism/bgutil-ytdlp-pot-provider, approved
   2026-12-23): `node build/main.js` in `/tmp/pot/server`, Node from
   `~/.local/node24/bin`, verified at `http://127.0.0.1:4416/ping`.
2. **Server**: `PORT=8080 .venv/bin/python server/server.py`, verified at
   `http://127.0.0.1:8080/health` (`/health` itself is public, returns `200`
   with `pin_required: true/false` — a `401` there means some *other* app
   owns the port. `start.sh` cross-checks `pin_required` against config, so
   a PIN edited in but not yet applied by a restart is flagged, not trusted).
3. **Tailscale + Funnel**: if `tailscaled` isn't running (normal after a
   Linux reboot — Crostini has no TUN) it starts
   `sudo /usr/local/bin/tailscaled --tun=userspace-networking` in tmux
   session `tailscaled` (sudo may ask your Linux password), then ensures
   Funnel proxies `https://penguin.tailc2ebea.ts.net` → `127.0.0.1:8080`
   and verifies `$FUNNEL_URL/health`. If Funnel is already serving, Tailscale
   is left completely alone.

Then open:

- TV: `https://mathurmaster47.github.io/La_Discoteca/?server=https://penguin.tailc2ebea.ts.net`
- Controller: `https://mathurmaster47.github.io/La_Discoteca/controller.html?server=https://penguin.tailc2ebea.ts.net`
- Logs: `tmux attach -t discoteca` / `tmux attach -t pot` (Ctrl-b, d = detach),
  or `~/.local/state/la-discoteca/{server,pot}.log`
- Stop: `tmux kill-session -t discoteca; tmux kill-session -t pot; tailscale funnel off`

### PIN / config

Config lives in `~/.config/la-discoteca.env` (`start.sh` creates a template
if absent, never overwrites it, `chmod 600`). **Funnel is public** — anyone
with the link can reach the server — so set a PIN there:

```bash
# ~/.config/la-discoteca.env  (sourced as shell: no spaces around =, quote a
# PIN with spaces/specials e.g. LA_DISCOTECA_PIN='my pin!'; never commit it)
LA_DISCOTECA_PIN='pick-a-real-one'
PORT=8080
#POT_DIR=$HOME/pot/server   # provider under ~/ so reboots cannot wipe it
```

Then `./start.sh restart`. The script reminds you a PIN is set but never
prints it. Optional knobs: `LA_DISCOTECA_DIR` (repo clone location),
`LA_DISCOTECA_FUNNEL_URL` (different hostname, e.g. a Pi), `POT_DIR`/`POT_PORT`.
A PIN edit only takes effect on `./start.sh restart` — until then the running
server keeps its old PIN (or none), and `start.sh check` will say so.

### What can go wrong (and the fix)

| Symptom | Cause / fix |
|---|---|
| Nothing reachable, SSH down | Laptop closed / Linux shut down kills server, provider **and** tailscaled. Nothing can start them remotely. Open the Chromebook, start Linux, `cd ~/tv/La_Discoteca/La_Discoteca && ./start.sh`. Keep it plugged in / awake while playing. |
| After a reboot everything is down | Expected: tailscaled (userspace, started by hand) and tmux sessions don't survive Linux shutdown. `./start.sh` restarts them; sudo password prompt is normal. |
| `provider build missing: /tmp/pot/server/build/main.js` | `/tmp` was wiped. Rebuild once: `export PATH="$HOME/.local/node24/bin:$PATH"` → `rm -rf /tmp/pot` → `git clone https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /tmp/pot` → `cd /tmp/pot/server && npm ci && npx tsc` → re-run `./start.sh`. Server still runs meanwhile; YouTube downloads may fail 403. (Longer-term fix: build it under `~/` instead of `/tmp`, set `POT_DIR` in the env file.) |
| `Node not found` | Expected `~/.local/node24/bin/node` (Node 22+). Restore that install or put Node on PATH, re-run. |
| `Port 8080 is in use but /health is not La Discoteca` | Stale server or another app. Script prints the listener; stop that PID / `tmux kill-session -t discoteca` yourself, re-run. It won't kill unknown processes for you. |
| `Python venv missing` | `cd ~/tv/La_Discoteca/La_Discoteca && python3 -m venv .venv && .venv/bin/pip install -r server/requirements.txt` — CPU-only torch on the Chromebook, check disk first. Also `.venv/bin/pip install -U bgutil-ytdlp-pot-provider` for the yt-dlp plugin. |
| Tailscale logged out / Funnel needs enabling | Script prints the command/URL; **you** sign in / approve Funnel in the browser, then re-run `./start.sh`. |
| Funnel configured but HTTPS times out | Laptop asleep/offline, Funnel disabled in the Tailscale admin console, or DNS/cert lag (script already waits 45s). Check `tailscale funnel status` and `curl -v https://penguin.tailc2ebea.ts.net/health`. Local `http://127.0.0.1:8080/` still works on the Chromebook. |
| Health shows a dep `false` | e.g. `demucs`/`ffmpeg` missing — script names it and the install command; then `./start.sh restart`. |
| Downloads 403 / 429 | PO-token provider down (see above) or YouTube throttling. Check `curl http://127.0.0.1:4416/ping`; wait/retry for 429. |
| Disk full | Cache + downloads grow; script warns under 2 GB free. Free space, re-run. |

### Raspberry Pi 5 notes (brief, undecided)

Same `start.sh` works on a Pi with these differences: install Tailscale
normally (systemd service — no `--tun=userspace-networking` dance, survives
reboots; `sudo systemctl enable --now tailscaled`. If that service is stopped,
`start.sh` tells you to start it rather than launching a manual userspace
daemon over it, which would use different state and look logged out), set
`LA_DISCOTECA_FUNNEL_URL=https://<pi-name>.<tailnet>.ts.net` in the env file
(script also learns it from `tailscale funnel status`), build the PO-token
provider under `~/` not `/tmp` (`POT_DIR=$HOME/pot/server` in the env file),
use system Node 22+ (no `~/.local/node24` needed), and
`sudo apt install -y python3-venv tmux ffmpeg` before creating the venv.
Do not run `start.sh` as root/from a systemd unit as-is: it expects an
interactive user (sudo prompt, tmux owned by that user); a boot unit should
run it as the normal user, after tailscaled is up. Expect
Demucs to be slow on 4 GB RAM (one song at a time, cache helps), watch
heat/SD-card wear from the cache, and keep the PIN on — Funnel is public
wherever it runs. Auto-start on boot: `pi/install-pi.sh` installs deps, venv, env template and
`pi/la-discoteca.service` (systemd, runs `start.sh` as your user after
tailscaled). Pi move still undecided — files ready, nothing installed on a Pi yet.

## Architecture — what runs where

```
GitHub Pages (static UI only, no processing)
  https://mathurmaster47.github.io/La_Discoteca/              <- TV screen (docs/index.html)
  https://mathurmaster47.github.io/La_Discoteca/controller.html <- controller (docs/controller.html)
        |  fetch https://penguin.tailc2ebea.ts.net/state (Funnel) or http://<server-ip>:8765/state (legacy LAN), /health, /play, ...
        v
Chromebook / Pi server (server/server.py, port 8080 via Funnel; 8765 legacy LAN) — all the real work
        |- yt-dlp    -> audio
        |- Demucs    -> instrumental, cached by video id
        |- LRCLIB / transcript / Whisper -> lyrics
        |- GET /     -> fallback controller (same file as docs/controller.html)
        |- GET /tv   -> TV DJ deck (same file as docs/index.html, server/tv.html)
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

## Connection refused? Check in this order (legacy LAN/8765 route)

> Below is the older direct-LAN setup on port 8765. The current route is
> Funnel on 8080 (top of this README); use these only for deliberate LAN use.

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
cd ~/tv/La_Discoteca/La_Discoteca   # repo root: .venv lives HERE, not in server/
python3 -m venv .venv
.venv/bin/pip install -r server/requirements.txt  # CPU-only torch on Chromebook
.venv/bin/pip install -U bgutil-ytdlp-pot-provider # yt-dlp PO-token plugin
./start.sh                          # preferred: starts + verifies everything
# manual legacy alternative: PORT=8765 .venv/bin/python server/server.py
```

- Chromebook/Crostini: install the **CPU** build of torch or pip will pull
  gigabytes of CUDA libraries. Check disk space first. Then do the ChromeOS
  port-forwarding step above or the TV/tablet cannot reach port 8765.
- Pi: `sudo apt install -y python3-pip ffmpeg` first; give the Pi a
  static/reserved IP in the router so the saved address never changes.
- Without yt-dlp/Demucs the server still serves UI/state/health and reports
  exactly what is missing; use **＋ File** upload (non-karaoke) to test
  playback end-to-end.
- Environment knobs: `PORT` (server default 8765; `start.sh`/env set 8080
  for Funnel — they must match), `DEMUCS_MODEL`, `WHISPER_MODEL`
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
TV screen shows the setup panel — press **OK**, type the Funnel address
`https://penguin.tailc2ebea.ts.net`, Enter to save. It is stored on the TV
(localStorage for the Pages origin). Back (461) exits the app.
Remove: `ares-install --device mathur2 --remove com.mmaster54.ladiscoteca`

## Controller

- Pages: `https://mathurmaster47.github.io/La_Discoteca/controller.html?server=https://penguin.tailc2ebea.ts.net`
- Fallback: `https://penguin.tailc2ebea.ts.net/` (controller) and
  `https://penguin.tailc2ebea.ts.net/tv` (TV deck) — served by
  the server itself, address filled in automatically.
- `docs/controller.html` and `server/controller.html` are identical copies;
  edit one, copy it over the other. Same for `docs/index.html` / `server/tv.html`.
- Server-served UIs auto-detect their own origin as the server (LAN or
  Funnel), so no setup card: controller at `/`, TV deck at `/tv`
  (e.g. `https://penguin.tailc2ebea.ts.net/tv`). Setup collapses once
  connected; tap **Server** to reopen it.

Type a song/artist and tap **Search** (or just press Play), paste a song
link, or paste a **playlist link** — Play starts its first song and queues
the rest, ＋ Queue adds them all (max queue 20; duplicates, private, live,
deleted and over-long entries are skipped and counted). Choose karaoke
on/off. Controls: play/pause/resume/seek/volume/next, local audio upload,
**★ Favourites** and **Recent** (tap ▶/＋/☆ on any row; recent is recorded
when a song actually starts, clearable with a two-tap confirm), and
**lyrics timing** −0.5s/+0.5s/Reset (+ = lyrics earlier, for when they lag
the singing; TV remote ◀ ▶ does the same). Volume, lyrics offset,
favourites and history persist on the server (`server/data/settings.json`,
`library.json` — corrupt files fall back to defaults, never block boot);
volume and the karaoke toggle also persist on the controller device.

## Features

- Paste a YouTube link in any language; karaoke mode strips vocals with
  our Rust MDX-Net stripper (`rust-stripper/`, ort ONNX, UVR_MDXNET_KARA
  29MB model in `models/`, instrumental = original − 1.05×predicted vocals;
  Python ONNX fallback `server/mdx_strip.py`, then Demucs fallback).
  Benchmarked on the N100 Chromebook, 20s clip: Rust MDX 20.5s, Python MDX
  34s, Demucs 168s, MDX Inst_HQ_3 156s. Centre-cancel (K12 trick) was
  removed: vocals not stripped well enough. v1.4.3: evenly-spaced chunks
  (step 248 since v1.4.6 A/B: ~5% fewer chunks, output
  indistinguishable from 232 on the Chromebook test clip; 256 rejected
  for seam artefacts), ORT Level3, peak-scale not hard-clip,
  sub-bass bins protected, Rust->Python->Demucs fallback on any failure,
  MDX works without Demucs installed, cached instrumentals stamped so
  stripper fixes re-strip old cache. Tune with DISCOTECA_STRIP_THREADS /
  DISCOTECA_STRIP_STEP / DISCOTECA_STRIP_COMPENSATE. v1.4.6 progressive
  strip: MDX strips in 45s segments (4s context, trimmed), each segment
  publishes an immutable full-duration splice (stripped prefix + original
  tail, `?mode=prog&seg=N`), and playback starts once the stripped
  frontier is far enough ahead to stay ahead (threshold from measured
  strip rate; slower-than-realtime Python path starts later). Later
  splices swap in near the frontier; final instrumental swaps with a
  distinct URL. v1.4.7: Resume/Pause override during the hold now
  swaps to the first prog splice once its frontier is ahead of the
  playhead (before, splices were built but never loaded and vocals
  played until the final swap); a strip that dies with an unloaded
  splice loads it; first-segment trim/splice failure falls back to a
  whole-song strip. Whisper fallback defers while any strip is running
  (LRCLIB/transcript stay immediate) and retries in the background, so
  it no longer contends CPU/RAM with stripping or holds playback.
  Non-karaoke plays original audio. v1.6.0: free-forever route. StemSplit's 5 free minutes rejected
  (songs may last hours). Primary is now MVSep: free registered account
  = 50 separations/day, <=10min/100MB each, BS Roformer (sep_type 40,
  SDR instrum 18.20, lead+backing removed); songs over 9 min auto-chunk
  into <=9min pieces and rejoin (~450 min/day free). Set MVSEP_API_KEY
  in ~/.config/la-discoteca.env (mvsep.com sign up > API page).
  v1.6.2: cloud-only (no local fallback when a cloud key is set).
  MVSep result stem is typed "Other" (fixed: previously missed, job
  looked stuck at a fake 47%); queue_count/current_order/eta_seconds
  logged, real phase progress, 600s queue wait (MVSEP_TIMEOUT_S).
  Second free provider: Free.ai (30k tokens/day, ~10 songs/day),
  FREEAI_API_KEY in env. Verified live: MVSep strip 48s.
  v1.6.3: controller Stripping toggle Auto/MVSep/Free.ai (persisted
  server setting, POST /strip-provider); chosen provider tried first,
  other free provider is fallback. Auto = MVSep first.
  v1.6.5: transliteration for all scripts (Devanagari, Gurmukhi
  Punjabi, Bengali, Tamil, Telugu, Kannada, Malayalam, Gujarati,
  Oriya, Urdu/Arabic, Cyrillic, Greek, Hebrew, Armenian, Georgian,
  Hangul); cached lyrics filled on serve; Pronunciation toggle in
  controller (persisted, POST /transliteration). Start command on
  Chromebook: ladiscoteca
  v1.6.6: no translation line -- original + transliteration only.
  v1.6.7: Free.ai verified live (Perfect 264s: POST /v1/music/separate/
  synchronous ~106s, total strip 114s; /v1/audio/separate/ 404s; stem
  URLs are relative paths). Quality parity with MVSep on same song
  (RMS ratio 0.822 vs 0.821, correlation 0.9975). tokens field was
  14187 for 264s (~54/s), so the 30k/day free pool is ~2 long songs,
  not ~10 -- MVSep stays primary. Groq Whisper lyrics fallback
  (GROQ_API_KEY, whisper-large-v3-turbo) after LRCLIB/captions,
  before local Whisper; runs during stripping (no CPU fight).
  Local Whisper was silently broken (PyAV metadata_errors TypeError
  in faster-whisper decode -- Jhumka Patola got no lyrics): audio is
  now pre-decoded to raw 16k mono via ffmpeg and passed as an array.
  Old "none" lyrics records rebuild once (lyrics_v/groq_tried).
  TV: clean song title only (no YouTube/channel junk), subtle
  loading dots instead of stripping %/paused-waiting text.
  Local KARA progressive (only if cloud-only opted out): UVR_MDXNET_3_9662 (all-vocals)
  measured 73s per 20s Sapphire clip on N100 (3.7x realtime, centre RMS
  0.225 vs KARA 0.246 vs orig 0.307) -- cleaner but too slow; available
  via LA_DISCOTECA_MDX_MODEL.
  HF ZeroGPU rejected (5 GPU-min/day free), Replicate/Colab paid or
  disconnect-prone, Pi 5 CPU slower than Chromebook. v1.5.0: user test 2026-12-25 took
  ~4 min locally and backing vocals stayed audible (KARA keeps them by
  design; Inst_HQ_3 removes them but is ~7.8x realtime on the N100).
  Fix: cloud stripping, fastest first. Primary StemSplit (HTDemucs FT
  GPU; independent 2026 benchmark ~42s end-to-end per 4-min song vs
  LALAL.AI 58s / Moises 75s; 5 free minutes, then credits 1/s,
  $2/10min-$30/300min at stemsplit.io/pricing, checked 2026-12-25):
  set `STEMSPLIT_API_KEY` in `~/.config/la-discoteca.env`
  (stemsplit.io sign up > Settings > API Keys; quality
  `STEMSPLIT_QUALITY=FAST|BALANCED|BEST`, default BALANCED,
  instrumental-only MP3, 2s polling). Backup Music.AI (Moises API,
  `MUSIC_AI_API_KEY`, workflow `music-ai/stems-vocals-accompaniment`,
  instrumental stem listed $0.05/min at music.ai/pricing). Any cloud
  failure falls back to the next provider, then local progressive MDX.
  Keys go in the env file only (never chat); `./start.sh restart`.
  Model profiles: stripper now supports Inst_HQ_3 (6144/3072, direct
  instrumental, compensate 1.022) via `LA_DISCOTECA_MDX_MODEL`.
  Training our own model: feasible later (small U-Net spectrogram mask,
  MUSDB18 + Demucs-distilled targets, ONNX export), but days of training
  for likely worse quality than MDX — not worth it vs Rust inference now.
- Lyrics: LRCLIB synced → LRCLIB plain → YouTube transcript → Whisper
  tiny/base; original + Devanagari→Roman transliteration + translation
  (free MyMemory endpoint, no key; override with `TRANSLATE_URL`, disable
  with `LA_DISCOTECA_NO_TRANSLATE=1`).
- Synced line highlighting when timestamps exist; otherwise auto-scroll plus
  TV remote ▲▼ manual scroll. Optional queue that never interrupts the song.
- TV: two spinning disco discs, smooth lyric animation, Back (461) exits,
  OK opens server settings, live Connected/refused status.

## API

`GET /health`, `GET /state`, `GET /search?q=&limit=` (yt-dlp metadata only,
5-min cache), `GET /library`, `GET /` + `GET /controller.html` (fallback
controller), `GET /tv` + `GET /tv.html` (TV deck), `GET /audio/<id>?mode=karaoke|original`, `GET /lyrics/<id>`,
`POST /play /pause /resume /seek /volume /queue /next /ended /upload
/tv-report /playlist /favourite /history-clear /lyrics-offset`.
Search/playlist expansion is serialised, capped (12 results / 50 playlist
entries fetched) and never holds the state lock, so TV/controller polls
keep flowing while YouTube is slow.
CORS: reflects `https://mathurmaster47.github.io` (and localhost), allows
private-network preflights.

## Known limits

- Mixed content (above) may block the Pages UI from reaching the http LAN
  server, especially the controller in a normal browser. Fallback controller
  on the server itself avoids it.
- YouTube extraction is via yt-dlp for personal use; YouTube may
  block/throttle, Premium does not provide a download API. Home IPs work far
  better than cloud IPs.
- Processing time: progressive start after the first segments (full strip ≈ 1× song length Rust, slower Python); deleted after done (favourites kept).
- Lyrics quality depends on LRCLIB coverage; Whisper/transcript fallback is
  approximate. Translation uses a free rate-limited endpoint.
- TV UI targets Chromium 68 (webOS 5): no optional chaining/nullish
  coalescing; audio autoplay, virtual keyboard, iframe focus and the
  Pages→LAN call must be confirmed on the real TV.
- One song processed at a time (low RAM); queue waits its turn.
