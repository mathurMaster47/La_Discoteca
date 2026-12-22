# 🪩 La Discoteca v1.0.1

Karaoke controller: **TV = display + speaker**, **tablet/phone/laptop = controller**,
**Raspberry Pi 5 (4GB) = always-on server**. Same server code runs on a Chromebook for testing.

```
Tablet controller ──POST /play──▶ Pi server ──yt-dlp──▶ audio
                                     │  └─Demucs──▶ instrumental (cached by video id)
                                     │  └─LRCLIB / transcript / Whisper──▶ lyrics
TV app ──GET /state (1s poll)──▶ Pi ──GET /audio, /lyrics──▶ TV plays + shows lyrics
Tablet pause/seek/volume ──▶ Pi state ──▶ TV obeys within ~1s
```

## Features (v1)
- Paste a YouTube link in any language; karaoke mode strips vocals with Demucs
  (`htdemucs`, two-stems, segmented for 4GB RAM, one song at a time, cached by video id).
- Non-karaoke mode plays the original extracted audio.
- Lyrics: LRCLIB synced → LRCLIB plain → YouTube transcript → Whisper tiny/base.
- Lyrics shown as original + Devanagari→Roman transliteration (pure Python,
  optional `indic-transliteration`) + translation (free MyMemory endpoint, no key;
  override with `TRANSLATE_URL`, disable with `LA_DISCOTECA_NO_TRANSLATE=1`).
- Synced line highlighting when timestamps exist; otherwise auto-scroll plus
  TV remote ▲▼ manual scroll.
- Optional queue (`Add to queue`) that never interrupts the current song.
- Controller: play/pause/resume/seek/volume/next, local audio upload for testing.
- TV: two spinning disco discs, smooth Apple-style lyric animation, Back (461) exits,
  OK opens server-address settings.

## Pi setup
```bash
sudo apt update && sudo apt install -y python3-pip ffmpeg
cd la-discoteca/server
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python3 server.py            # http://<pi-ip>:8765
```
Find the Pi IP with `hostname -I`. Give the Pi a static/reserved IP in the router
so the TV address never changes. Optional autostart: a systemd unit running
`python3 server.py` from this folder.

Environment knobs: `PORT` (default 8765), `DEMUCS_MODEL`, `WHISPER_MODEL` (tiny/base),
`LA_DISCOTECA_DATA` (cache folder).

## Chromebook test mode
No Pi needed to test the UI/state:
```bash
cd la-discoteca/server && python3 server.py
```
Open `http://localhost:8765` (controller). Without yt-dlp/Demucs the server still
serves UI/state and reports exactly what is missing; use **Upload local audio**
(non-karaoke) to test playback end-to-end. Install deps with pip for full mode.
Note: in Crostini the TV/tablet may not reach the container port — test controller
locally, use the Pi for real TV sessions.

## Tablet / phone controller
Same Wi-Fi as the Pi → open `http://<pi-ip>:8765` in any browser. Paste link,
choose karaoke on/off, **Play now** or **Add to queue**. Keep the tab open for controls.

## TV app install (LG webOS 5)
```bash
cd la-discoteca
unzip -o la-discoteca-tv-v1.0.1.zip
ares-package tv-app
ls *.ipk
ares-install --device mathur2 com.mmaster54.ladiscoteca_1.0.1_all.ipk
ares-launch --device mathur2 com.mmaster54.ladiscoteca
```
First launch: press **OK** on the remote, set the Pi address
(e.g. `http://192.168.0.10:8765`), OK to save. It is stored on the TV.
Remove: `ares-install --device mathur2 --remove com.mmaster54.ladiscoteca`

## API
`POST /play /pause /resume /seek /volume /queue /next /ended /upload /tv-report`,
`GET /state`, `GET /audio/<id>?mode=karaoke|original`, `GET /lyrics/<id>`, `GET /` controller.

## Known limits
- YouTube extraction is via yt-dlp for personal use; YouTube may block/throttle,
  Premium does not provide a download API. Home (Pi) IPs work far better than cloud IPs.
- Processing time: Demucs on Pi 5 ≈ 1–3× song length first play; cached after that.
- Lyrics quality depends on LRCLIB coverage; Whisper/transcript fallback is approximate.
- Translation uses a free rate-limited endpoint; lines may come back blank.
- TV app targets Chromium 68 (webOS 5): no optional chaining/top-level await;
  audio autoplay and virtual keyboard behaviour must be confirmed on the real TV.
- One song processed at a time (4GB RAM); queue waits its turn.
