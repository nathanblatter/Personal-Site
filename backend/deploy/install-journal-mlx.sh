#!/usr/bin/env bash
# Install or update the journal's local transcription service on newmini.
# Run it from the main mini; host setup, NOT part of the Docker deploy. The journal
# worker uses this service when OpenAI is unreachable and for "Redo this entry".
# Re-running is safe.
set -euo pipefail

TARGET="${1:-newmini}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LABEL=com.nathanblatter.journal-mlx
URL=http://100.82.114.43:4310

echo "==> files to $TARGET"
ssh "$TARGET" 'mkdir -p ~/journal-mlx ~/Library/LaunchAgents'
scp -q "$REPO/backend/app/journal_mlx_server.py" "$TARGET:journal-mlx/journal_mlx_server.py"
scp -q "$REPO/backend/deploy/$LABEL.plist" "$TARGET:Library/LaunchAgents/$LABEL.plist"

echo "==> python environment, model download and launchd service"
ssh "$TARGET" 'bash -s' <<'REMOTE'
set -euo pipefail
export PATH=/opt/homebrew/bin:$PATH
LABEL=com.nathanblatter.journal-mlx
VENV="$HOME/journal-mlx/venv"
command -v ffmpeg >/dev/null || brew install ffmpeg
# Homebrew's versioned opt path survives patch upgrades (a venv built on a deleted
# pyenv Python caused the 2026-10-19 outage).
"$VENV/bin/python" -c 'import sys' 2>/dev/null || {
  rm -rf "$VENV"
  /opt/homebrew/opt/python@3.14/bin/python3.14 -m venv "$VENV"
}
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet mlx-audio==0.6.13 fastapi uvicorn python-multipart
"$VENV/bin/python" -c 'import sys; sys.path.insert(0, sys.argv[1]); import journal_mlx_server as s
from huggingface_hub import snapshot_download; snapshot_download(s.MODEL_REPO)' "$HOME/journal-mlx"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist"
REMOTE

echo "==> waiting for health"
for _ in $(seq 1 30); do
  if out=$(curl -sf -m 3 "$URL/health"); then echo "OK: $out"; exit 0; fi
  sleep 1
done
echo "service did not become healthy; check /tmp/journal-mlx.log on $TARGET" >&2
exit 1
