#!/usr/bin/env bash
# La Discoteca on Raspberry Pi 5 — one-time install. Safe to re-run.
# What can go wrong: no network, disk full, wrong user, Tailscale not signed
# in, Node too old, Demucs OOM on 4GB. Every step checks and says the fix.
set -eu
set -o pipefail 2>/dev/null || true
REPO="${LA_DISCOTECA_DIR:-$HOME/La_Discoteca}"
say(){ printf '%s\n' "$*"; }
[ "$(id -u)" -ne 0 ] || { say "Run as your normal user, not root (sudo is used where needed)."; exit 1; }
df -Pk "$HOME" | awk 'NR==2 && $4<4194304 {exit 1}' || { say "Need 4GB+ free disk for venv/Demucs cache."; exit 1; }
sudo apt update && sudo apt install -y python3-venv tmux ffmpeg git curl || exit 1
command -v node >/dev/null && [ "$(node -v | sed 's/v//;s/\..*//')" -ge 22 ] || say "WARN: Node 22+ needed for PO-token provider (install from nodesource), downloads may 403 until then."
[ -f "$REPO/server/server.py" ] || git clone https://github.com/mathurMaster47/La_Discoteca.git "$REPO" || exit 1
cd "$REPO" || exit 1
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -r server/requirements.txt || { say "pip failed — check network/disk, re-run."; exit 1; }
.venv/bin/pip install -U bgutil-ytdlp-pot-provider || say "WARN: PO-token plugin failed, downloads may 403."
mkdir -p "$HOME/.config"
[ -f "$HOME/.config/la-discoteca.env" ] || { umask 077; printf 'PORT=8080\nPOT_DIR=%s/pot/server\n#LA_DISCOTECA_PIN=pick-a-real-one\n' "$HOME" > "$HOME/.config/la-discoteca.env"; }
say "Set LA_DISCOTECA_PIN in ~/.config/la-discoteca.env (Funnel is public)."
command -v tailscale >/dev/null || say "Install Tailscale, sign in yourself, enable Funnel, then: sudo tailscale funnel --bg 8080"
case "$USER$REPO" in *'|'*|*'&'*|*$'\n'*) say "User/repo path has characters sed cannot safely substitute; edit pi/la-discoteca.service by hand."; exit 1;; esac
sed "s|User=pi|User=$USER|; s|/home/pi/La_Discoteca|$REPO|g" pi/la-discoteca.service | sudo tee /etc/systemd/system/la-discoteca.service >/dev/null
[ -s /etc/systemd/system/la-discoteca.service ] || { say "systemd unit is empty — install failed."; exit 1; }
sudo systemctl daemon-reload
sudo systemctl enable la-discoteca.service || { say "systemctl enable failed — boot auto-start NOT enabled."; exit 1; }
systemctl is-enabled la-discoteca.service >/dev/null || { say "Unit not enabled — check systemctl status la-discoteca."; exit 1; }
say "Done. Start now: ./start.sh   Boot auto-start: enabled (systemd, after tailscaled)."
say "Still yours: Node 22+ + PO-token provider build, Tailscale sign-in + Funnel enable, PIN in ~/.config/la-discoteca.env. Then ./start.sh check."
