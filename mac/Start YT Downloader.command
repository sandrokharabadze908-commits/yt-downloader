#!/bin/bash
# YT Downloader for Mac: double-click to start. Close this window (or press Ctrl+C) to stop.
# First start sets everything up by itself (about 2-4 minutes). Nothing needs an admin password.

PORT=8765
HOME_DIR="$HOME/Library/Application Support/YT Downloader"
APP_DIR="$HOME_DIR/app"
BIN_DIR="$HOME_DIR/bin"
KEYS="$HOME_DIR/keys.txt"
REPO_ZIP="https://codeload.github.com/sandrokharabadze908-commits/yt-downloader/zip/refs/heads/main"
export PATH="$BIN_DIR:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31m%s\033[0m\n' "$*"; read -r -p "Press Enter to close."; exit 1; }
mkdir -p "$HOME_DIR" "$BIN_DIR" || fail "Couldn't create $HOME_DIR"
cd "$HOME_DIR" || exit 1

# Already running? Just open the page.
if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
  say "YT Downloader is already running. Opening it..."
  open "http://localhost:$PORT"; exit 0
fi

# 1. uv: installs Python and the app's packages (no admin, lives in ~/.local/bin).
if ! command -v uv >/dev/null 2>&1; then
  say "First start: installing uv (Python manager)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh || fail "Couldn't install uv. Check your internet and try again."
fi

# 2. ffmpeg + ffprobe (static Apple Silicon / Intel builds, unless Homebrew already has them).
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  say "First start: downloading ffmpeg..."
  ARCH=$([ "$(uname -m)" = "arm64" ] && echo arm64 || echo amd64)
  for t in ffmpeg ffprobe; do
    curl -fL# "https://ffmpeg.martin-riedl.de/redirect/latest/macos/$ARCH/release/$t.zip" -o "$BIN_DIR/$t.zip" \
      || fail "Couldn't download $t."
    unzip -oq "$BIN_DIR/$t.zip" -d "$BIN_DIR" && rm -f "$BIN_DIR/$t.zip"
    chmod +x "$BIN_DIR/$t"; xattr -d com.apple.quarantine "$BIN_DIR/$t" 2>/dev/null
  done
fi

# 3. Latest app code from GitHub (keeps the old copy if you're offline).
say "Getting the latest version of the app..."
TMP=$(mktemp -d)
if curl -fsSL "$REPO_ZIP" -o "$TMP/app.zip" && unzip -q "$TMP/app.zip" -d "$TMP"; then
  rm -rf "$APP_DIR" && mv "$TMP"/yt-downloader-*/ "$APP_DIR"
elif [ ! -d "$APP_DIR" ]; then
  fail "Couldn't download the app. Check your internet and try again."
else
  echo "Offline: using the copy from last time."
fi
rm -rf "$TMP"

# 4. Python packages (fast after the first time; yt-dlp is always updated because sites change often).
say "Checking Python packages..."
cd "$APP_DIR" || exit 1
[ -d "$HOME_DIR/venv" ] || uv venv -q --python 3.13 "$HOME_DIR/venv" || fail "Couldn't set up Python."
VIRTUAL_ENV="$HOME_DIR/venv" uv pip install -q -r requirements.txt || fail "Couldn't install packages."
VIRTUAL_ENV="$HOME_DIR/venv" uv pip install -q -U yt-dlp || echo "(yt-dlp update skipped)"

# 5. API keys: asked once, saved in keys.txt (open that file to change them later).
if [ ! -f "$KEYS" ]; then
  say "One-time setup: paste your keys (press Enter to skip any of them)."
  read -r -p "Anthropic API key (for AI commentary): " K1
  read -r -p "ElevenLabs API key (for voiceovers, optional): " K2
  read -r -p "Apify token (for the Discover tab, optional): " K3
  { echo "# YT Downloader keys. Edit and restart the app to change them."
    echo "ANTHROPIC_API_KEY=$K1"; echo "ELEVENLABS_API_KEY=$K2"; echo "APIFY_TOKEN=$K3"
    echo "# AI_MODEL=claude-sonnet-5-5"; } > "$KEYS"
  chmod 600 "$KEYS"
fi
set -a; . "$KEYS"; set +a
for v in ANTHROPIC_API_KEY ELEVENLABS_API_KEY APIFY_TOKEN; do [ -z "${!v}" ] && unset "$v"; done

# 6. Start. Local only (127.0.0.1), so no password is needed. Uses every CPU core.
export DATA_DIR="$HOME_DIR/data" FFMPEG_THREADS=0 PREVIEW_PARALLEL=6
rm -rf "$DATA_DIR/exports"  # old export zips are already in your Downloads; this keeps the disk from filling up
( for _ in $(seq 60); do sleep 1
    curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && { open "http://localhost:$PORT"; break; }
  done ) &
say "YT Downloader is running at http://localhost:$PORT"
echo "Keep this window open while you work. Close it (or press Ctrl+C) to stop."
echo "Your keys: $KEYS"
exec "$HOME_DIR/venv/bin/uvicorn" app:app --host 127.0.0.1 --port "$PORT"
