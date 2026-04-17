#!/bin/bash
# jpr-transcribe.sh — Transcribe a Just Press Record .m4a and save to Notion Daily Note
# Called by jpr-watcher.sh (or manually for testing) with the path to a .m4a file

set -uo pipefail

FILE="$1"

[[ "$FILE" != *.m4a ]] && exit 0
[[ ! -e "$FILE" ]] && exit 0

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROCESSED_FILE="$HOME/.jpr-processed"
LOG_DIR="$SCRIPT_DIR/logs"
LOG="$LOG_DIR/jpr-transcribe.log"

mkdir -p "$LOG_DIR"

# If called manually (not via the watcher), ensure the file is marked as processed
# so the watcher won't re-queue it when iCloud re-emits events on the file.
if ! grep -qF "$FILE" "$PROCESSED_FILE" 2>/dev/null; then
    echo "$FILE" >> "$PROCESSED_FILE"
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Processing: $FILE" >> "$LOG"

# If the file is a dataless iCloud placeholder, trigger download and wait.
if ls -lO "$FILE" 2>/dev/null | grep -q dataless; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] File is dataless — requesting iCloud download..." >> "$LOG"
    while ls -lO "$FILE" 2>/dev/null | grep -q dataless; do
        /usr/bin/brctl download "$FILE" 2>/dev/null || true
        sleep 5
    done
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] iCloud download complete." >> "$LOG"
fi

# Prefer a virtualenv co-located with the scripts (.venv/bin/python3) so
# pip-installed deps (httpx, python-dotenv, mlx-whisper) are guaranteed to
# be importable. Fall back to whichever python3 is first on PATH — useful
# if the user installed deps globally or via another mechanism. We never
# call /usr/bin/python3 directly because Apple's system Python is marked
# externally-managed (PEP 668) and won't have user-installed packages.
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python3"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="$(command -v python3)"
"$PYTHON_BIN" "$SCRIPT_DIR/jpr-to-notion.py" "$FILE" >> "$LOG" 2>&1

STATUS=$?
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Done (exit $STATUS): $FILE" >> "$LOG"
