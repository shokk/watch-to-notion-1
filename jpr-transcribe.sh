#!/bin/bash
# jpr-transcribe.sh — Transcribe a Just Press Record .m4a and save to a daily note
# Called by jpr-watcher.sh (or manually for testing) with the path to a .m4a file
#
# Usage: jpr-transcribe.sh [-d notion|obsidian] [-p <transcriptions-subdir>] <path-to-m4a>
#   -d  Destination backend (default: notion)
#   -p  Transcriptions subdir relative to vault root (passed through to jpr-to-obsidian.py)

set -uo pipefail

DESTINATION="notion"
PATH_ARG=()
while getopts ":d:p:" opt; do
    case "$opt" in
        d) DESTINATION="$OPTARG" ;;
        p) PATH_ARG=(-p "$OPTARG") ;;
        :) echo "Option -$OPTARG requires an argument." >&2; exit 1 ;;
        \?) echo "Unknown option: -$OPTARG" >&2; exit 1 ;;
    esac
done
shift $((OPTIND - 1))

if [[ "$DESTINATION" != "notion" && "$DESTINATION" != "obsidian" ]]; then
    echo "Invalid destination '$DESTINATION'. Must be 'notion' or 'obsidian'." >&2
    exit 1
fi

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
# brctl download kicks off the sync; after that we just poll every 5 s.
# Give up after 2 minutes so a stuck download doesn't hang the job forever.
if ls -lO "$FILE" 2>/dev/null | grep -q dataless; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] File is dataless — requesting iCloud download..." >> "$LOG"
    /usr/bin/brctl download "$FILE" 2>/dev/null || true
    WAIT=0
    while ls -lO "$FILE" 2>/dev/null | grep -q dataless; do
        if (( WAIT >= 120 )); then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] ERROR: iCloud download timed out after 120 s — removing from processed list so watcher retries on next iCloud event" >> "$LOG"
            grep -vF "$FILE" "$PROCESSED_FILE" > "${PROCESSED_FILE}.tmp" && mv "${PROCESSED_FILE}.tmp" "$PROCESSED_FILE"
            exit 1
        fi
        sleep 5
        (( WAIT += 5 ))
    done
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] iCloud download complete (waited ${WAIT}s)." >> "$LOG"
fi

# Prefer a virtualenv co-located with the scripts (.venv/bin/python3) so
# pip-installed deps (httpx, python-dotenv, mlx-whisper) are guaranteed to
# be importable. Fall back to whichever python3 is first on PATH — useful
# if the user installed deps globally or via another mechanism. We never
# call /usr/bin/python3 directly because Apple's system Python is marked
# externally-managed (PEP 668) and won't have user-installed packages.
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python3"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="$(command -v python3)"
# -p is an obsidian-only option (vault subdir); don't forward it to other backends.
if [[ "$DESTINATION" == "obsidian" ]]; then
    "$PYTHON_BIN" "$SCRIPT_DIR/jpr-to-$DESTINATION.py" "${PATH_ARG[@]}" "$FILE" >> "$LOG" 2>&1
else
    "$PYTHON_BIN" "$SCRIPT_DIR/jpr-to-$DESTINATION.py" "$FILE" >> "$LOG" 2>&1
fi

STATUS=$?
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Done (exit $STATUS): $FILE" >> "$LOG"
