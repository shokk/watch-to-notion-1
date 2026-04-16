#!/bin/bash
# jpr-watcher.sh — Watch Just Press Record iCloud folder for new .m4a files
# Managed by launchd via com.watch-to-notion.plist

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
JPR_DIR="$HOME/Library/Mobile Documents/iCloud~com~openplanetsoftware~just-press-record/Documents"
PROCESSED_FILE="$HOME/.jpr-processed"
LOG_DIR="$SCRIPT_DIR/logs"

mkdir -p "$LOG_DIR"
touch "$PROCESSED_FILE"

# On startup, mark all existing .m4a files in TODAY's folder as already seen.
# This prevents reprocessing after restarts and avoids duplicates from manually
# recovered files. Only today's folder matters; old dates are ignored entirely.
TODAY=$(date '+%Y-%m-%d')
TODAY_DIR="$JPR_DIR/$TODAY"
if [ -d "$TODAY_DIR" ]; then
    find "$TODAY_DIR" -name "*.m4a" 2>/dev/null | while IFS= read -r EXISTING; do
        if ! grep -qF "$EXISTING" "$PROCESSED_FILE" 2>/dev/null; then
            echo "$EXISTING" >> "$PROCESSED_FILE"
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] Startup: marking as seen: $(basename "$EXISTING")" >> "$LOG_DIR/jpr-transcribe.log"
        fi
    done
fi

/opt/homebrew/bin/fswatch \
    --recursive \
    --extended \
    --include '\.m4a$' \
    --latency 1.0 \
    -0 \
    "$JPR_DIR" | while IFS= read -r -d '' FILE; do
    [[ "$FILE" != *.m4a ]] && continue

    # Only process files from today's date folder; silently skip everything else
    DATE_FOLDER=$(basename "$(dirname "$FILE")")
    TODAY=$(date '+%Y-%m-%d')
    [[ "$DATE_FOLDER" != "$TODAY" ]] && continue

    if grep -qF "$FILE" "$PROCESSED_FILE" 2>/dev/null; then
        continue
    fi
    echo "$FILE" >> "$PROCESSED_FILE"
    nohup "$SCRIPT_DIR/jpr-transcribe.sh" "$FILE" >> "$LOG_DIR/jpr-transcribe.log" 2>&1 &
done
