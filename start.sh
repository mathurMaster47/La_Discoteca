#!/usr/bin/env bash
# La Discoteca — foolproof start / restart (Chromebook Crostini; Pi notes in README)
#
#   ./start.sh            start whatever is missing, verify everything (safe to re-run)
#   ./start.sh restart    restart the server + PO-token provider, then verify
#   ./start.sh check      report only, start nothing, create nothing
#   ./start.sh --help
#
# Exit codes: 0 = everything up · 2 = server+Funnel up but degraded (PO-token
#             provider down, dep missing, stale code, PIN not actually live)
#             · 1 = server or Funnel down
#
# Pieces, in order:
#   1. PO-token provider  /tmp/pot/server, node build/main.js, http://127.0.0.1:4416/ping
#      (/tmp may be wiped on Linux reboot — this script says exactly how to rebuild it)
#   2. Server             .venv/bin/python server/server.py, PORT=8080, /health
#   3. Tailscale+Funnel   tailscaled --tun=userspace-networking (Crostini has no TUN;
#                         daemon dies on Linux reboot), Funnel -> 127.0.0.1:8080
# Server + provider run in tmux sessions "discoteca" and "pot" (tailscaled, if this
# script has to start it, in "tailscaled"), so they survive closing the terminal/SSH.
# They do NOT survive the laptop closing / Linux shutting down — nothing can start
# them remotely then; open the Chromebook, start Linux, re-run this script.
#
# Config: ~/.config/la-discoteca.env (template created if absent, never overwritten)
#   LA_DISCOTECA_PIN=...        optional but strongly recommended: Funnel is public
#   PORT=8080                   server port (must match the Funnel target)
#   LA_DISCOTECA_DIR=...        repo clone, if not ~/tv/La_Discoteca/La_Discoteca
#   LA_DISCOTECA_FUNNEL_URL=... e.g. on a Pi, where the hostname is not "penguin"
#   POT_DIR=...                 PO-token provider server dir (default /tmp/pot/server;
#                               put it under ~/ on a Pi so a reboot cannot wipe it)
set -u
set -o pipefail

MODE="start"
case "${1:-}" in
  ""|start) MODE="start" ;;
  restart)  MODE="restart" ;;
  check|status) MODE="check" ;;
  -h|--help|help)
    awk 'NR==1{next} /^#/{sub(/^# ?/,""); print; next} {exit}' "$0"
    exit 0 ;;
  *) echo "Unknown argument: $1  (try: start | restart | check | --help)" >&2; exit 1 ;;
esac

# ---------- output helpers ----------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_B=$'\033[1m'; C_0=$'\033[0m'
else C_OK=""; C_WARN=""; C_ERR=""; C_B=""; C_0=""; fi
say()  { printf '%s\n' "$*"; }
ok()   { printf '%s  OK %s %s\n' "$C_OK" "$C_0" "$*"; }
warn() { printf '%s WARN%s %s\n' "$C_WARN" "$C_0" "$*"; }
err()  { printf '%s FAIL%s %s\n' "$C_ERR" "$C_0" "$*" >&2; }
fix()  { printf '       Fix: %s\n' "$*"; }
head2(){ printf '\n%s== %s ==%s\n' "$C_B" "$*" "$C_0"; }

DEGRADED=""   # non-fatal problems (PO-token provider)
FATAL=""      # server / Funnel problems
note_degraded() { DEGRADED="${DEGRADED:+$DEGRADED; }$1"; }
note_fatal()    { FATAL="${FATAL:+$FATAL; }$1"; }

# ---------- config / env file ----------
ENV_FILE="${LA_DISCOTECA_ENV:-$HOME/.config/la-discoteca.env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  if ! ( set -a; . "$ENV_FILE" ) 2>/dev/null; then
    err "Config file has a syntax error: $ENV_FILE"
    fix "open it, fix the bad line (format: NAME=value, no spaces around =), re-run ./start.sh"
    exit 1
  fi
  set -a; . "$ENV_FILE"; set +a
  [ "$MODE" = "check" ] || chmod 600 "$ENV_FILE" 2>/dev/null || true   # may hold PIN; check mutates nothing
elif [ "$MODE" != "check" ]; then
  mkdir -p "$(dirname "$ENV_FILE")" 2>/dev/null || true
  if ( umask 077; cat > "$ENV_FILE" <<'EOF'
# La Discoteca config — sourced by start.sh and by the server. Keep private (chmod 600).
# Uncomment and set a PIN: the Tailscale Funnel URL is reachable by anyone who has it.
# This file is sourced as shell: no spaces around =, quote the PIN if it has
# spaces/special characters, e.g. LA_DISCOTECA_PIN='my pin!'. Never commit it.
#LA_DISCOTECA_PIN=change-me
# Cloud vocal removal (fastest first). StemSplit: sign up at stemsplit.io
# (5 free minutes), Settings > API Keys, paste key here (never in chat).
#STEMSPLIT_API_KEY=sk_live_paste-key-here
#STEMSPLIT_QUALITY=BALANCED
# Music.AI (Moises API) backup: sign up at music.ai, Settings > Applications.
#MUSIC_AI_API_KEY=paste-key-here
# Without any key the local MDX stripper runs (slow, backing vocals audible).
PORT=8080
#POT_DIR=$HOME/pot/server
#LA_DISCOTECA_DIR=$HOME/tv/La_Discoteca/La_Discoteca
#LA_DISCOTECA_FUNNEL_URL=https://penguin.tailc2ebea.ts.net
EOF
  ) 2>/dev/null; then
    say "Created config template: $ENV_FILE (set LA_DISCOTECA_PIN in it — Funnel is public)"
    set -a; . "$ENV_FILE"; set +a
  else
    warn "Could not create $ENV_FILE — continuing with defaults, no PIN."
  fi
fi

PORT="${PORT:-8080}"
POT_PORT="${POT_PORT:-4416}"
POT_DIR="${POT_DIR:-/tmp/pot/server}"
FUNNEL_URL="${LA_DISCOTECA_FUNNEL_URL:-https://penguin.tailc2ebea.ts.net}"
FUNNEL_URL="${FUNNEL_URL%/}"
case "$PORT" in ''|*[!0-9]*|0*) err "PORT='$PORT' is not a valid port (check $ENV_FILE)"; exit 1;; esac
case "$POT_PORT" in ''|*[!0-9]*|0*) err "POT_PORT='$POT_PORT' is not a valid port"; exit 1;; esac
[ "$PORT" -le 65535 ] && [ "$POT_PORT" -le 65535 ] || { err "PORT/POT_PORT must be 1-65535"; exit 1; }
printf '%s' "$FUNNEL_URL" | grep -Eq '^https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.ts\.net$' \
  || { err "LA_DISCOTECA_FUNNEL_URL must be https://<name>.ts.net with no path/port"; exit 1; }

# Repo clone: explicit config > folder this script sits in > known Chromebook path > fallbacks
SCRIPT_DIR="$(cd "$(dirname "$0")" 2>/dev/null && pwd || echo "$HOME")"
REPO=""
for cand in "${LA_DISCOTECA_DIR:-}" "$SCRIPT_DIR" \
            "$HOME/tv/La_Discoteca/La_Discoteca" "$HOME/La_Discoteca" "$HOME/la-discoteca"; do
  [ -n "$cand" ] && [ -f "$cand/server/server.py" ] && { REPO="$cand"; break; }
done
[ -n "$REPO" ] || REPO="${LA_DISCOTECA_DIR:-$HOME/tv/La_Discoteca/La_Discoteca}"

LOG_DIR="$HOME/.local/state/la-discoteca"
[ "$MODE" = "check" ] || mkdir -p "$LOG_DIR" 2>/dev/null || true

# One run at a time (two runs racing tmux/Funnel helps nobody)
if [ "$MODE" != "check" ] && command -v flock >/dev/null 2>&1; then
  mkdir -p "$LOG_DIR" 2>/dev/null; exec 9>"$LOG_DIR/start.lock" || true
  if ! flock -n 9; then
    err "Another start.sh is already running."
    fix "wait for it to finish, then re-run. (Lock: $LOG_DIR/start.lock)"
    exit 1
  fi
fi

# ---------- small utilities ----------
FETCH_CODE="000"; FETCH_BODY=""
fetch() { # fetch URL -> sets FETCH_CODE/FETCH_BODY, returns 0 if any HTTP reply
  local url="$1" out=""
  FETCH_CODE="000"; FETCH_BODY=""
  if command -v curl >/dev/null 2>&1; then
    out="$(curl -sSL --max-redirs 3 -m 5 -w $'\n%{http_code}' "$url" 2>/dev/null)" || true
  elif command -v python3 >/dev/null 2>&1; then
    out="$(python3 - "$url" <<'PY' 2>/dev/null
import sys, urllib.request, urllib.error
try:
    r = urllib.request.urlopen(sys.argv[1], timeout=5)
    print(r.read(65536).decode("utf-8", "replace")); print(r.status)
except urllib.error.HTTPError as e:
    print(e.read(65536).decode("utf-8", "replace")); print(e.code)
except Exception:
    print(""); print("000")
PY
)" || true
  else
    return 1
  fi
  FETCH_CODE="$(printf '%s' "$out" | tail -n 1)"
  FETCH_BODY="$(printf '%s' "$out" | sed '$d')"
  case "$FETCH_CODE" in ''|*[!0-9]*) FETCH_CODE="000";; esac
  [ "$FETCH_CODE" != "000" ]
}

health_is_discoteca() { # strict: right service, ok, expected port, has version/deps
  # A 401 alone proves nothing (any PIN-protected app answers 401) and the
  # word la-discoteca in some other page proves nothing either.
  [ "$FETCH_CODE" = "200" ] || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq '"ok": *true' || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq '"service": *"la-discoteca"' || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq "\"port\": *$PORT(,|})" || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq '"version": *"[0-9]' || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq '"deps":' || return 1
}
health_version() { printf '%s' "$FETCH_BODY" | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' | head -n1; }
check_health_extras() { # uses FETCH_BODY from a successful /health; deps + PIN actually live
  local dep
  for dep in yt_dlp demucs ffmpeg; do
    if printf '%s' "$FETCH_BODY" | grep -Eq "\"$dep\": *false"; then
      warn "server reports $dep = false — that feature will fail."
      fix "cd $REPO && .venv/bin/pip install -r server/requirements.txt  (ffmpeg: sudo apt install -y ffmpeg), then ./start.sh restart"
      note_degraded "$dep missing"
    fi
  done
  if printf '%s' "$FETCH_BODY" | grep -Eq '"faster_whisper": *false' \
     && printf '%s' "$FETCH_BODY" | grep -Eq '"whisper": *false'; then
    warn "server reports no Whisper — lyrics fallback will fail."
    note_degraded "whisper missing"
  fi
  # PIN in the env file is not proof the running server has it (it may predate
  # the edit). /health is public and reports pin_required without revealing it.
  if [ -n "${LA_DISCOTECA_PIN:-}" ]; then
    case "$LA_DISCOTECA_PIN" in change-me|your-pin|pin|1234|0000|pick-a-real-one)
      warn "LA_DISCOTECA_PIN is a guessable placeholder — change it in $ENV_FILE, then ./start.sh restart"
      note_degraded "placeholder PIN";; esac
    if printf '%s' "$FETCH_BODY" | grep -Eq '"pin_required": *true' && command -v curl >/dev/null 2>&1; then
      # Verify the VALUE, not just presence: PIN via stdin config, never argv.
      _pin_code="$(printf 'header = "X-Discoteca-Pin: %s"\n' "$LA_DISCOTECA_PIN" | curl -s -o /dev/null -w '%{http_code}' -m 5 -K - "http://127.0.0.1:$PORT/state" 2>/dev/null || echo 000)"
      if [ "$_pin_code" = "401" ] || [ "$_pin_code" = "429" ]; then
        warn "PIN in $ENV_FILE is NOT the running server's PIN — controller will say Wrong PIN."
        fix "./start.sh restart   (applies the PIN from $ENV_FILE)"
        note_degraded "config PIN differs from running PIN"
      fi
    fi
    if printf '%s' "$FETCH_BODY" | grep -Eq '"pin_required": *false'; then
      warn "PIN is set in $ENV_FILE but the RUNNING server has no PIN (started before the edit?) — Funnel is unprotected right now."
      fix "./start.sh restart   (applies the PIN)"
      note_degraded "PIN set in config but not live in running server"
    fi
  elif printf '%s' "$FETCH_BODY" | grep -Eq '"pin_required": *true'; then
    warn "Running server requires a PIN but none is set in $ENV_FILE (stale process from an older config) — the old PIN still applies."
    fix "./start.sh restart   (applies the current config; set LA_DISCOTECA_PIN first if Funnel stays public)"
    note_degraded "running server PIN differs from config"
  fi
}
server_up() {
  fetch "http://127.0.0.1:$PORT/health" || return 1
  health_is_discoteca
}
pot_up() {
  fetch "http://127.0.0.1:$POT_PORT/ping" || return 1
  [ "$FETCH_CODE" = "200" ] || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq '"server_uptime": *[0-9]' || return 1
  printf '%s' "$FETCH_BODY" | grep -Eq '"version": *"[0-9]'
}
funnel_up() {
  fetch "$FUNNEL_URL/health" || return 1
  health_is_discoteca
}

wait_for() { # wait_for LABEL TIMEOUT_SECS FUNCTION [TMUX_SESSION_TO_WATCH]
  local label="$1" timeout="$2" fn="$3" session="${4:-}" waited=0
  local deadline=$((SECONDS + timeout))
  while [ "$SECONDS" -lt "$deadline" ]; do
    waited=$((timeout - (deadline - SECONDS)))
    "$fn" && return 0
    if [ -n "$session" ] && tmux_has "$session" \
       && tmux capture-pane -t "$session" -p 2>/dev/null | grep -q "\[start.sh\] $session exited"; then
      say "       $session process already exited — not waiting the full ${timeout}s."
      return 1
    fi
    sleep 1
    [ $((waited % 10)) -eq 0 ] && [ "$waited" -gt 0 ] && say "       …still waiting for $label (${waited}s/${timeout}s)"
  done
  "$fn"
}

port_listener() { # best-effort "who is on this port"
  local p="$1" out=""
  if command -v ss >/dev/null 2>&1; then
    out="$(ss -ltnp "sport = :$p" 2>/dev/null | tail -n +2)"
  fi
  if [ -z "$out" ] && command -v lsof >/dev/null 2>&1; then
    out="$(lsof -nP -iTCP:"$p" -sTCP:LISTEN 2>/dev/null | tail -n +2)"
  fi
  if [ -z "$out" ] && command -v fuser >/dev/null 2>&1; then
    out="$(fuser "$p/tcp" 2>&1)"
  fi
  printf '%s' "$out"
}

tmux_has() { tmux has-session -t "$1" 2>/dev/null; }
tmux_tail() { tmux capture-pane -t "$1" -p 2>/dev/null | grep -v '^[[:space:]]*$' | tail -n 15; }

start_tmux() { # start_tmux SESSION WORKDIR COMMAND LOGFILE
  local session="$1" workdir="$2" cmd="$3" log="$4" inner log_kb
  log_kb="$(du -k "$log" 2>/dev/null | awk '{print $1}')"
  case "$log_kb" in ''|*[!0-9]*) : ;; *) [ "$log_kb" -gt 5120 ] && mv -f "$log" "$log.1" 2>/dev/null || true ;; esac
  inner="{ $cmd; echo \"[start.sh] $session exited rc=\$? at \$(date) — pane kept for logs; re-run ./start.sh to restart\"; sleep infinity; } 2>&1 | tee -a $(printf '%q' "$log")"
  # 9>&- : tmux server must not inherit start.sh flock FD, else lock held forever
  tmux new-session -d -s "$session" -c "$workdir" \
    "bash -o pipefail -lc $(printf '%q' "$inner")" 9>&-
}

find_node() {
  if [ -x "$HOME/.local/node24/bin/node" ]; then echo "$HOME/.local/node24/bin/node"
  elif command -v node >/dev/null 2>&1; then command -v node
  else echo ""; fi
}

pot_rebuild_instructions() {
  local pot_root; pot_root="$(dirname "$POT_DIR")"
  # Never print a recursive delete of a path we have not validated: a
  # mistyped POT_DIR=$HOME/server would otherwise become rm -rf $HOME.
  case "$POT_DIR" in
    */pot/server|*/bgutil-ytdlp-pot-provider/server) : ;;
    *) pot_root="" ;;
  esac
  cat <<EOF
       The PO-token provider (Brainicism/bgutil-ytdlp-pot-provider, approved
       2026-12-23) is missing — if it lived in /tmp, Linux may have wiped it
       on reboot. Rebuild it once (POT_DIR=$POT_DIR):
         export PATH="\$HOME/.local/node24/bin:\$PATH"
         ${pot_root:+rm -rf \"$pot_root\"   # only the partial/old provider copy}
         git clone https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git ${pot_root:+\"$pot_root\"}
         cd \"$POT_DIR\" && npm ci && npx tsc && test -f build/main.js && echo BUILD-OK
         cd $REPO && ./start.sh
       Longer term: build it under \$HOME (e.g. \$HOME/pot/server) and set
       POT_DIR to that in $ENV_FILE, so reboots cannot wipe it.
       (Use a release tag matching the yt-dlp plugin if npm ci complains:
        git clone --single-branch --branch <tag> ...  — see that repo's README.)
       Until then the server still runs, but YouTube downloads may fail with 403.
EOF
}

# ---------- preflight ----------
head2 "La Discoteca $MODE — repo: $REPO · port $PORT · Funnel: $FUNNEL_URL"
PREFLIGHT_FATAL=0
if [ ! -f "$REPO/server/server.py" ]; then
  err "Server code not found: $REPO/server/server.py"
  fix "clone it:  mkdir -p ~/tv/La_Discoteca && git clone https://github.com/mathurMaster47/La_Discoteca.git ~/tv/La_Discoteca/La_Discoteca"
  fix "or set LA_DISCOTECA_DIR in $ENV_FILE to the real clone, then re-run."
  PREFLIGHT_FATAL=1
fi
if [ ! -x "$REPO/.venv/bin/python" ]; then
  err "Python venv missing: $REPO/.venv/bin/python"
  fix "cd $REPO && python3 -m venv .venv && .venv/bin/pip install -r server/requirements.txt"
  fix "Chromebook: CPU-only torch (see README) and check disk space first — do not let pip pull CUDA builds."
  PREFLIGHT_FATAL=1
fi
if ! command -v tmux >/dev/null 2>&1; then
  err "tmux is not installed (server/provider run in tmux so they survive terminal/SSH closing)."
  fix "sudo apt update && sudo apt install -y tmux   then re-run ./start.sh"
  PREFLIGHT_FATAL=1
fi
if ! command -v curl >/dev/null 2>&1 && ! command -v python3 >/dev/null 2>&1; then
  err "Neither curl nor python3 found — cannot verify health endpoints."
  fix "sudo apt install -y curl   then re-run ./start.sh"
  PREFLIGHT_FATAL=1
fi
command -v ffmpeg >/dev/null 2>&1 || warn "ffmpeg not on PATH — downloads/conversion will fail. Fix: sudo apt install -y ffmpeg"
if [ -d "$REPO" ]; then
  avail_kb="$(df -Pk "$REPO" 2>/dev/null | awk 'NR==2 {print $4}')"
  case "$avail_kb" in ''|*[!0-9]*) : ;;
    *) [ "$avail_kb" -lt 2097152 ] && warn "Low disk space (<2 GB free where the repo/cache lives) — downloads and Demucs cache may fail. Free space, then re-run." ;;
  esac
fi
if [ "$PREFLIGHT_FATAL" -ne 0 ]; then
  if [ "$MODE" = "check" ]; then
    warn "Preflight problems above: even if something is up now, recovery after a reboot will fail until fixed. Reporting status anyway."
    note_degraded "preflight broken (see above)"
  else
    say ""
    err "Not starting anything until the above is fixed. Nothing was changed."
    exit 1
  fi
else
  ok "preflight (repo, venv, tmux)"
fi

# yt-dlp side of the PO-token provider (plugin inside the venv)
if [ -x "$REPO/.venv/bin/python" ] && ! "$REPO/.venv/bin/python" -m pip show bgutil-ytdlp-pot-provider >/dev/null 2>&1; then
  warn "yt-dlp plugin bgutil-ytdlp-pot-provider not in the venv — PO tokens will not be used even if the provider runs."
  fix "cd $REPO && .venv/bin/pip install -U bgutil-ytdlp-pot-provider"
  note_degraded "yt-dlp PO-token plugin missing"
fi

# ---------- restart: stop our tmux sessions (never unknown processes) ----------
if [ "$MODE" = "restart" ]; then
  head2 "Restart: stopping tmux sessions discoteca + pot (Tailscale left alone)"
  for s in discoteca pot; do
    if tmux_has "$s"; then tmux kill-session -t "$s" 2>/dev/null && say "  stopped tmux session: $s"; fi
  done
  waited=0
  while [ "$waited" -lt 10 ] && { server_up || pot_up; }; do sleep 1; waited=$((waited + 1)); done
  if server_up || pot_up; then
    err "Port $PORT or $POT_PORT is still answering after killing our tmux sessions — something else (stale server?) owns it."
    say "       Port $PORT listener: $(port_listener "$PORT")"
    say "       Port $POT_PORT listener: $(port_listener "$POT_PORT")"
    fix "identify it above; if it is a stale La Discoteca/provider, stop that PID yourself (kill <pid>), then re-run ./start.sh. This script never kills unknown processes."
    exit 1
  fi
fi

# ---------- 1. PO-token provider ----------
head2 "1/3 PO-token provider (127.0.0.1:$POT_PORT)"
NODE_BIN="$(find_node)"
if pot_up; then
  ok "provider already answering /ping — leaving it alone"
elif [ "$MODE" = "check" ]; then
  err "provider not answering http://127.0.0.1:$POT_PORT/ping"
  [ -f "$POT_DIR/build/main.js" ] || pot_rebuild_instructions
  [ -n "$NODE_BIN" ] || fix "Node missing too: expected ~/.local/node24/bin/node (Node 22+). Restore that install, then re-run."
  note_degraded "PO-token provider down"
elif [ ! -f "$POT_DIR/build/main.js" ]; then
  err "provider build missing: $POT_DIR/build/main.js  (/tmp was probably wiped by a Linux reboot)"
  pot_rebuild_instructions
  note_degraded "PO-token provider missing (rebuild steps above)"
elif [ -z "$NODE_BIN" ]; then
  err "Node not found (looked in ~/.local/node24/bin and PATH) — provider cannot start."
  fix "restore Node 22+ at ~/.local/node24 (so ~/.local/node24/bin/node exists), or install Node and put it on PATH, then re-run ./start.sh"
  note_degraded "Node missing, PO-token provider down"
else
  node_major="$("$NODE_BIN" -v 2>/dev/null | sed 's/^v//; s/\..*//')"
  case "$node_major" in ''|*[!0-9]*) : ;;
    *) [ "$node_major" -lt 22 ] && warn "Node $("$NODE_BIN" -v 2>/dev/null) is old; the provider wants Node 22+. It may still work — /ping decides." ;;
  esac
  listener="$(port_listener "$POT_PORT")"
  if [ -n "$listener" ]; then
    err "Port $POT_PORT is in use but /ping does not answer — stale/broken provider?"
    say "       Listener: $listener"
    fix "if that is a stale provider: tmux kill-session -t pot  (or kill its PID), then re-run ./start.sh"
    note_degraded "PO-token port $POT_PORT blocked by stale process"
  else
    if tmux_has pot; then
      warn "tmux session 'pot' exists but /ping fails — restarting that session once."
      tmux_tail pot | sed 's/^/       pot| /'
      tmux kill-session -t pot 2>/dev/null || true; sleep 1
    fi
    say "  starting provider in tmux session 'pot' ($NODE_BIN build/main.js --port $POT_PORT)"
    start_tmux pot "$POT_DIR" \
      "cd $(printf '%q' "$POT_DIR") && $(printf '%q' "$NODE_BIN") build/main.js --port $POT_PORT" \
      "$LOG_DIR/pot.log"
    if wait_for "PO-token provider" 30 pot_up pot; then
      ok "provider up: http://127.0.0.1:$POT_PORT/ping"
    else
      err "provider did not answer /ping within 30s."
      tmux_tail pot | sed 's/^/       pot| /'
      fix "read the lines above / $LOG_DIR/pot.log; common causes: partial /tmp build (rebuild steps in README), old Node, port clash. Then re-run ./start.sh"
      note_degraded "PO-token provider failed to start"
    fi
  fi
fi

# ---------- 2. Server ----------
head2 "2/3 Server (127.0.0.1:$PORT)"
SERVER_OK=0
if server_up; then
  ok "server already healthy — leaving it alone (./start.sh restart forces a fresh one)"
  say "       $FETCH_BODY"
  code_ver="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' "$REPO/server/server.py" 2>/dev/null | head -n1)"
  run_ver="$(health_version)"
  if [ -n "$code_ver" ] && [ -n "$run_ver" ] && [ "$code_ver" != "$run_ver" ]; then
    warn "Running server is v$run_ver but code on disk is v$code_ver — stale process, new fixes are NOT live."
    fix "./start.sh restart"
    note_degraded "stale server v$run_ver (code v$code_ver)"
  fi
  check_health_extras
  SERVER_OK=1
elif [ "$MODE" = "check" ]; then
  err "server not healthy at http://127.0.0.1:$PORT/health"
  listener="$(port_listener "$PORT")"
  [ -n "$listener" ] && say "       Port $PORT listener (stale server?): $listener"
  fix "run ./start.sh to start it; if a stale process owns the port, stop that PID first."
  note_fatal "server down"
else
  listener="$(port_listener "$PORT")"
  if [ -n "$listener" ]; then
    err "Port $PORT is in use but /health is not La Discoteca — stale server or another app."
    say "       Listener: $listener"
    fix "if it is a stale La Discoteca: tmux kill-session -t discoteca  (or kill its PID), then re-run ./start.sh. If it is another app, free port $PORT or change PORT in $ENV_FILE *and* the Funnel target to match."
    note_fatal "port $PORT blocked by another process"
  else
    if tmux_has discoteca; then
      warn "tmux session 'discoteca' exists but /health fails — restarting that session once."
      tmux_tail discoteca | sed 's/^/       discoteca| /'
      tmux kill-session -t discoteca 2>/dev/null || true; sleep 1
    fi
    say "  starting server in tmux session 'discoteca' (PORT=$PORT .venv/bin/python server/server.py)"
    # PIN etc. are sourced from the env file inside the pane — never put on a command line.
    server_cmd="set -a; [ -f $(printf '%q' "$ENV_FILE") ] && . $(printf '%q' "$ENV_FILE"); set +a; export PORT=$PORT; cd $(printf '%q' "$REPO") && .venv/bin/python server/server.py"
    start_tmux discoteca "$REPO" "$server_cmd" "$LOG_DIR/server.log"
    if wait_for "server /health" 60 server_up discoteca; then
      ok "server up: http://127.0.0.1:$PORT/health"
      say "       $FETCH_BODY"
      SERVER_OK=1
      check_health_extras
    else
      err "server did not become healthy within 60s."
      tmux_tail discoteca | sed 's/^/       discoteca| /'
      fix "read the lines above / $LOG_DIR/server.log (tmux attach -t discoteca to watch live; Ctrl-b then d to detach). Common: venv/deps broken, port clash, disk full. Fix, then re-run ./start.sh"
      note_fatal "server failed to start"
    fi
  fi
fi

# ---------- 3. Tailscale + Funnel ----------
head2 "3/3 Tailscale Funnel ($FUNNEL_URL -> 127.0.0.1:$PORT)"
FUNNEL_OK=0
if [ "$SERVER_OK" -ne 1 ]; then
  warn "skipping Funnel check — fix the server first, then re-run ./start.sh (Funnel to a dead port only looks broken)."
elif funnel_up || { [ "$MODE" != "check" ] && sleep 3 && funnel_up; }; then
  ok "Funnel already serving /health — Tailscale left alone"
  FUNNEL_OK=1
elif [ "$MODE" = "check" ]; then
  err "Funnel not serving $FUNNEL_URL/health (local server is up)"
  fix "run ./start.sh — it starts tailscaled if needed and turns Funnel on. If it asks you to sign in / enable Funnel, that step is yours in the browser."
  note_fatal "Funnel down"
else
  TS_BIN=""; TSD_BIN=""
  [ -x /usr/local/bin/tailscale ]  && TS_BIN=/usr/local/bin/tailscale
  [ -x /usr/local/bin/tailscaled ] && TSD_BIN=/usr/local/bin/tailscaled
  [ -n "$TS_BIN" ]  || TS_BIN="$(command -v tailscale || true)"
  [ -n "$TSD_BIN" ] || TSD_BIN="$(command -v tailscaled || true)"

  if [ -z "$TS_BIN" ]; then
    err "tailscale CLI not found (/usr/local/bin/tailscale or PATH)."
    fix "restore the static Tailscale binaries to /usr/local/bin (tailscale + tailscaled, chmod +x), then re-run ./start.sh. Local server still works at http://127.0.0.1:$PORT/"
    note_fatal "tailscale missing"
  else
    daemon_running() {
      if command -v pgrep >/dev/null 2>&1; then pgrep -x tailscaled >/dev/null 2>&1
      else ps aux 2>/dev/null | grep -v grep | grep -q '[t]ailscaled'; fi
    }
    TS=("$TS_BIN")   # may become (sudo "$TS_BIN") if the socket needs it

    if ! daemon_running; then
      if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1 \
         && systemctl cat tailscaled.service >/dev/null 2>&1; then
        err "tailscaled is a systemd service here (Pi-style install) but not running — not starting a manual userspace daemon over it (different state = logged-out tailnet)."
        fix "sudo systemctl start tailscaled   (and: sudo systemctl enable tailscaled), then re-run ./start.sh"
        note_fatal "tailscaled systemd service stopped"
      elif [ -z "$TSD_BIN" ]; then
        err "tailscaled not running and binary not found (/usr/local/bin/tailscaled)."
        fix "restore the static Tailscale binaries to /usr/local/bin, then re-run ./start.sh"
        note_fatal "tailscaled missing"
      else
        say "  tailscaled is not running (normal after a Linux reboot — Crostini has no TUN, so it is started by hand)."
        say "  Starting it in tmux session 'tailscaled'; sudo may ask for your Linux password:"
        if sudo -v; then
          tmux_has tailscaled && tmux kill-session -t tailscaled 2>/dev/null
          start_tmux tailscaled "$HOME" "sudo $(printf '%q' "$TSD_BIN") --tun=userspace-networking" "$LOG_DIR/tailscaled.log"
          waited=0
          while [ "$waited" -lt 30 ] && ! daemon_running; do sleep 1; waited=$((waited + 1)); done
          if daemon_running; then ok "tailscaled started (userspace networking)"
          else
            err "tailscaled did not stay up within 30s."
            tmux_tail tailscaled | sed 's/^/       tailscaled| /'
            fix "read the lines above / $LOG_DIR/tailscaled.log; try manually: sudo $TSD_BIN --tun=userspace-networking"
            note_fatal "tailscaled failed to start"
          fi
        else
          err "sudo failed — cannot start tailscaled."
          fix "run it yourself in a terminal: sudo $TSD_BIN --tun=userspace-networking   (leave it running), then re-run ./start.sh"
          note_fatal "sudo refused for tailscaled"
        fi
      fi
    else
      ok "tailscaled already running"
    fi

    if daemon_running && [ -z "$FATAL" ]; then
      # Work out whether the CLI needs sudo for the daemon socket.
      if ! "$TS_BIN" status >/dev/null 2>&1; then
        if sudo -n "$TS_BIN" status >/dev/null 2>&1; then TS=(sudo "$TS_BIN")
        elif sudo -v 2>/dev/null && sudo "$TS_BIN" status >/dev/null 2>&1; then TS=(sudo "$TS_BIN")
        else
          err "tailscaled is running but 'tailscale status' cannot talk to it."
          fix "try: $TS_BIN status   and   sudo $TS_BIN status   — check tmux attach -t tailscaled / $LOG_DIR/tailscaled.log for socket errors, then re-run ./start.sh"
          note_fatal "tailscale CLI cannot reach daemon"
        fi
      fi
    fi

    if daemon_running && [ -z "$FATAL" ]; then
      status_out="$("${TS[@]}" status 2>&1 || true)"
      if printf '%s' "$status_out" | grep -qiE 'logged out|needslogin|needs login'; then
        err "Tailscale is logged out on this machine."
        fix "run:  ${TS[*]} up   and sign in yourself in the browser (this script never signs in for you), then re-run ./start.sh"
        note_fatal "tailscale logged out"
      elif printf '%s' "$status_out" | grep -qi 'tailscale is stopped'; then
        say "  Tailscale is stopped — bringing it up (${TS[*]} up)…"
        if command -v timeout >/dev/null 2>&1; then timeout 30 "${TS[@]}" up || true
        else "${TS[@]}" up || true; fi
        sleep 2
      fi
    fi

    if daemon_running && [ -z "$FATAL" ]; then
      # Learn the real Funnel URL from the daemon (Pi / renamed machine) if it differs.
      funnel_status="$("${TS[@]}" funnel status 2>&1 || true)"
      real_url="$(printf '%s' "$funnel_status" | grep -oE 'https://[A-Za-z0-9.-]+\.ts\.net' | head -n 1 || true)"
      if [ -n "$real_url" ] && [ "$real_url" != "$FUNNEL_URL" ]; then
        say "  Funnel URL from Tailscale is $real_url (using that instead of $FUNNEL_URL)"
        FUNNEL_URL="$real_url"
      fi

      if funnel_up; then
        ok "Funnel serving /health: $FUNNEL_URL/health"
        FUNNEL_OK=1
      elif printf '%s' "$funnel_status" | grep -Eq "127\.0\.0\.1:$PORT([^0-9]|$)"; then
        say "  Funnel is configured for port $PORT but HTTPS is not answering yet — waiting (DNS/cert can lag)…"
        if wait_for "Funnel HTTPS" 45 funnel_up; then
          ok "Funnel serving /health: $FUNNEL_URL/health"; FUNNEL_OK=1
        else
          err "Funnel configured but $FUNNEL_URL/health still fails after 45s."
          say "       ${TS[*]} funnel status said:"; printf '%s\n' "$funnel_status" | sed 's/^/       /'
          fix "check: laptop awake + online, Funnel still enabled for this machine in the Tailscale admin console, and curl -v $FUNNEL_URL/health for the exact error. Local server is fine at http://127.0.0.1:$PORT/"
          note_fatal "Funnel configured but unreachable"
        fi
      else
        say "  Turning Funnel on: ${TS[*]} funnel --bg $PORT"
        if command -v timeout >/dev/null 2>&1; then
          funnel_out="$(timeout 60 "${TS[@]}" funnel --bg "$PORT" 2>&1)"; funnel_rc=$?
        else
          funnel_out="$("${TS[@]}" funnel --bg "$PORT" 2>&1)"; funnel_rc=$?
        fi
        [ -n "$funnel_out" ] && printf '%s\n' "$funnel_out" | sed 's/^/       funnel| /'
        funnel_status="$("${TS[@]}" funnel status 2>&1 || true)"
        real_url="$(printf '%s' "$funnel_status" | grep -oE 'https://[A-Za-z0-9.-]+\.ts\.net' | head -n 1 || true)"
        [ -n "$real_url" ] && FUNNEL_URL="$real_url"
        if wait_for "Funnel HTTPS" 45 funnel_up; then
          ok "Funnel serving /health: $FUNNEL_URL/health"; FUNNEL_OK=1
        else
          err "Funnel did not come up (funnel command exit $funnel_rc)."
          if printf '%s' "$funnel_out" | grep -qiE 'https://login|enable|admin|consent|permission'; then
            fix "Tailscale wants you to enable Funnel / sign in: open the URL printed above, approve it yourself, then re-run ./start.sh"
          else
            fix "run it manually to see the full error: ${TS[*]} funnel --bg $PORT   then ${TS[*]} funnel status   — then re-run ./start.sh. Local server is fine at http://127.0.0.1:$PORT/"
          fi
          note_fatal "Funnel failed to start"
        fi
      fi
    fi
  fi
fi

# ---------- summary ----------
head2 "Summary"
if [ "$SERVER_OK" -eq 1 ]; then
  say "  Local health : http://127.0.0.1:$PORT/health"
  say "  Controller   : http://127.0.0.1:$PORT/   (on the Chromebook itself)"
fi
if [ "$FUNNEL_OK" -eq 1 ]; then
  say "  Public server: $FUNNEL_URL   (health: $FUNNEL_URL/health)"
  say "  TV screen    : https://mathurmaster47.github.io/La_Discoteca/?server=$FUNNEL_URL"
  say "  Controller   : https://mathurmaster47.github.io/La_Discoteca/controller.html?server=$FUNNEL_URL"
fi
if [ -n "${LA_DISCOTECA_PIN:-}" ]; then
  case "$DEGRADED" in *"PIN set in config but not live"*)
    say "  PIN          : set in $ENV_FILE but NOT live in the running server — ./start.sh restart applies it. (Not printed here.)" ;;
  *) say "  PIN          : set in $ENV_FILE — you will need it in the controller/TV. (Not printed here.)" ;; esac
elif [ "$FUNNEL_OK" -eq 1 ]; then
  DEGRADED="${DEGRADED:+$DEGRADED; }no PIN set but Funnel is public"
  warn "No LA_DISCOTECA_PIN set, but Funnel is PUBLIC — anyone with the link can control playback."
  fix "set LA_DISCOTECA_PIN in $ENV_FILE, then ./start.sh restart"
fi
say "  Logs         : tmux attach -t discoteca | tmux attach -t pot   (Ctrl-b then d = detach)"
say "                 $LOG_DIR/server.log · $LOG_DIR/pot.log"
say "  Stop         : tmux kill-session -t discoteca; tmux kill-session -t pot; tailscale funnel off"
say "  Remember     : closing the laptop / shutting down Linux kills server, provider"
say "                 and tailscaled. Next time: open Linux, cd $REPO, ./start.sh"

if [ -n "$FATAL" ]; then
  say ""; err "Not ready: $FATAL"
  say "Fix the FAIL line(s) above, then re-run ./start.sh (safe to re-run any time)."
  exit 1
fi
if [ -n "$DEGRADED" ]; then
  say ""; warn "Running, but degraded: $DEGRADED"
  say "Fix the degraded item(s) above, then re-run ./start.sh."
  exit 2
fi
say ""; ok "All up. Re-running ./start.sh any time is safe — it only starts what is missing."
exit 0
