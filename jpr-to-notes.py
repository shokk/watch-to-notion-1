#!/usr/bin/env python3
"""
jpr-to-notes.py — Transcribe a Just Press Record .m4a and save it as a note.

Usage: jpr-to-notes.py -d notion|obsidian [-p <transcriptions-subdir>] <path-to-m4a>

  -d  Destination backend: "notion" or "obsidian" (required)
  -p  Obsidian-only: transcriptions folder relative to vault root
      (default: vault root). Ignored for the notion destination.

Configuration: reads from .env in the same directory as this script.
  notion backend   — required: NOTION_TOKEN, DAILY_NOTES_DB, FALLBACK_DB
                      optional: HEADING (default: "On-the-Go Notes")
  obsidian backend — no destination-specific config; uses whichever vault
                      is currently open in Obsidian
  both backends    — optional: WHISPER_MODEL
                      (default: "mlx-community/whisper-large-v3-turbo")
                      optional smart formatting (raw transcript passed through
                      a local Ollama LLM to remove filler words, resolve
                      spoken self-corrections, and lightly format the text):
                        SMART_FORMAT=1 to enable (default: off — raw transcript)
                        OLLAMA_MODEL (default: "gemma4:latest")
                        OLLAMA_URL (default: "http://localhost:11434")
                        CUSTOM_VOCABULARY — comma-separated terms/names/jargon
                          the model should recognize and correct toward
                      On any Ollama error, falls back to the raw transcript
                      rather than losing the note.
"""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

import httpx
from dotenv import load_dotenv

# ── Config ────────────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(SCRIPT_DIR / ".env")

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")

# Smart-formatting config (optional; off by default)
SMART_FORMAT = os.getenv("SMART_FORMAT", "") == "1"
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma4:latest")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
CUSTOM_VOCABULARY = os.getenv("CUSTOM_VOCABULARY", "")

# Notion-only config — only required when the notion destination is used, so
# these are read lazily inside notion_headers()/etc. rather than at import
# time (an obsidian-only setup shouldn't need NOTION_TOKEN set at all).
NOTION_VERSION = "2022-06-28"
HEADING = os.getenv("HEADING", "On-the-Go Notes")
NOTION_LOCK_FILE = Path.home() / ".jpr-notion.lock"

# Obsidian-only config
OBSIDIAN_LOCK_FILE = Path.home() / ".jpr-obsidian.lock"
OBSIDIAN_JSON = Path.home() / "Library" / "Application Support" / "obsidian" / "obsidian.json"


# ── Shared: transcription ─────────────────────────────────────────────────────


def transcribe(audio_path: Path) -> str:
    """Run mlx-whisper on ``audio_path`` and return the transcript text.

    mlx-whisper has no stdout-only mode — it writes the transcript to a
    sidecar file in ``--output-dir`` named after the input file's stem
    (e.g. ``07-06-01.m4a`` → ``07-06-01.txt``). We point it at a temp
    directory and read the resulting .txt back.
    """
    # Prefer the mlx_whisper binary co-located with the Python interpreter
    # (i.e. inside the venv) so it works even when launchd's PATH doesn't
    # include the venv's bin directory.
    _venv_mlx = Path(sys.executable).parent / "mlx_whisper"
    mlx_whisper_bin = str(_venv_mlx) if _venv_mlx.is_file() else shutil.which("mlx_whisper")
    if not mlx_whisper_bin:
        raise RuntimeError(
            "mlx_whisper not found on PATH. Install with: pip install mlx-whisper"
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        result = subprocess.run(
            [
                mlx_whisper_bin,
                "--model", WHISPER_MODEL,
                "--output-format", "txt",
                "--output-dir", tmpdir,
                str(audio_path),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"mlx_whisper failed: {result.stderr}")

        txt_file = Path(tmpdir) / (audio_path.stem + ".txt")
        return txt_file.read_text().strip()


# ── Shared: time parsing ──────────────────────────────────────────────────────


def parse_time(filename_stem: str) -> str:
    """Convert Just Press Record filename '21-44-23' → '9:44 PM'."""
    parts = filename_stem.split("-")
    hour, minute = int(parts[0]), parts[1]
    ampm = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute} {ampm}"


# ── Shared: smart formatting (optional) ───────────────────────────────────────


def clean_and_format_transcript(raw_text: str) -> str:
    """Pass a raw Whisper transcript through a local Ollama model for cleanup.

    Scoped deliberately narrow: filler-word removal, resolving spoken
    self-corrections ("let's meet Tuesday, no, Wednesday" -> "let's meet
    Wednesday"), light punctuation/paragraph formatting, and correcting
    recognized custom-vocabulary terms. This does NOT attempt to improve
    transcription accuracy itself (that's mlx-whisper's job) and is designed
    for single-speaker dictation up to a few minutes long — sent to the
    model in one shot, no chunking (a few minutes of speech is well within
    a local LLM's context window; this is not the long-recording/diarization
    problem PlaudPoller solves).

    Falls back to the raw transcript unchanged on any Ollama error (model
    not pulled, daemon not running, request timeout, etc.) so a formatting
    hiccup never costs the underlying note.
    """
    if not raw_text.strip():
        return raw_text

    vocab_line = (
        f"Recognize and correctly spell these custom terms if they appear "
        f"(the raw transcript may have them misheard/misspelled): "
        f"{CUSTOM_VOCABULARY}\n"
        if CUSTOM_VOCABULARY else ""
    )
    system_prompt = (
        "You are a transcript cleanup assistant for short personal voice memos. "
        "Given a raw speech-to-text transcript:\n"
        "1. Remove filler words (um, uh, ah, like, you know).\n"
        "2. Resolve spoken self-corrections — e.g. 'let's meet Tuesday, no, "
        "Wednesday' becomes 'let's meet Wednesday'. Keep only the corrected "
        "version, drop the false start.\n"
        "3. Add natural punctuation and paragraph breaks; do not add headers "
        "or bullet points unless the speaker is clearly dictating a list.\n"
        f"{vocab_line}"
        "4. Do not summarize, shorten, or add any content that wasn't said. "
        "Output ONLY the cleaned transcript text, nothing else — no preamble, "
        "no explanation, no markdown code fences."
    )

    try:
        resp = httpx.post(
            f"{OLLAMA_URL}/api/generate",
            json={
                "model": OLLAMA_MODEL,
                "system": system_prompt,
                "prompt": raw_text,
                "stream": False,
                "options": {"temperature": 0.2},
            },
            timeout=60,
        )
        resp.raise_for_status()
        cleaned = resp.json().get("response", "").strip()
        return cleaned or raw_text
    except (httpx.HTTPError, json.JSONDecodeError, KeyError) as e:
        print(f"Smart-format skipped, using raw transcript (Ollama error: {e})", file=sys.stderr)
        return raw_text


# ── Notion backend ─────────────────────────────────────────────────────────────


def notion_headers():
    return {
        "Authorization": f"Bearer {os.environ['NOTION_TOKEN']}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def find_daily_note(date_str: str) -> Optional[str]:
    """Return the page ID of today's daily note, or None."""
    resp = httpx.post(
        f"https://api.notion.com/v1/databases/{os.environ['DAILY_NOTES_DB']}/query",
        headers=notion_headers(),
        json={
            "filter": {
                "property": "Title",
                "title": {"equals": date_str},
            }
        },
        timeout=30,
    )
    resp.raise_for_status()
    results = resp.json().get("results", [])
    return results[0]["id"] if results else None


def get_page_blocks(page_id: str) -> list:
    """Return all top-level blocks for a page."""
    blocks = []
    cursor = None
    while True:
        params = {"page_size": 100}
        if cursor:
            params["start_cursor"] = cursor
        resp = httpx.get(
            f"https://api.notion.com/v1/blocks/{page_id}/children",
            headers=notion_headers(),
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        blocks.extend(data.get("results", []))
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return blocks


def find_heading_block(blocks: list) -> Optional[str]:
    """Return the block ID of the configured heading.

    Prefers heading_3 (current default — matches typical daily-note section
    sizing). Also matches heading_2 for back-compat with daily notes written
    by older versions of this script that used heading_2.
    """
    for btype in ("heading_3", "heading_2"):
        for block in blocks:
            if block.get("type") != btype:
                continue
            texts = block[btype].get("rich_text", [])
            plain = "".join(t.get("plain_text", "") for t in texts)
            if plain.strip() == HEADING:
                return block["id"]
    return None


def make_paragraph(text: str) -> dict:
    return {
        "object": "block",
        "type": "paragraph",
        "paragraph": {
            "rich_text": [{"type": "text", "text": {"content": text}}]
        },
    }


def make_heading_3(text: str) -> dict:
    return {
        "object": "block",
        "type": "heading_3",
        "heading_3": {
            "rich_text": [{"type": "text", "text": {"content": text}}]
        },
    }


@contextmanager
def notion_lock() -> Iterator[None]:
    """Serialize Notion read-modify-write across concurrent script invocations.

    Two recordings can finish syncing within the same second; without this lock,
    each process would query the daily note before the other appended its
    heading, producing duplicate headings on the page.
    """
    with open(NOTION_LOCK_FILE, "w") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def append_blocks(parent_id: str, blocks: list):
    resp = httpx.patch(
        f"https://api.notion.com/v1/blocks/{parent_id}/children",
        headers=notion_headers(),
        json={"children": blocks},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def insert_after_block(page_id: str, after_block_id: str, text: str):
    """Insert a paragraph immediately after a specific block.

    Notion's ``after`` query parameter places the new child between existing
    children rather than appending at the end, which is what gives us
    newest-first ordering for free — every new transcript pushes the prior
    ones down without rewriting the whole section.
    """
    resp = httpx.patch(
        f"https://api.notion.com/v1/blocks/{page_id}/children",
        headers=notion_headers(),
        json={
            "children": [make_paragraph(text)],
            "after": after_block_id,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def create_fallback_note(date_str: str, time_display: str, transcript: str):
    """Create a standalone page in the fallback database."""
    resp = httpx.post(
        "https://api.notion.com/v1/pages",
        headers=notion_headers(),
        json={
            "parent": {"database_id": os.environ["FALLBACK_DB"]},
            "properties": {
                "title": {
                    "title": [{"type": "text", "text": {"content": f"{HEADING} — {date_str}"}}]
                }
            },
            "children": [make_paragraph(f"{time_display}: {transcript}")],
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def write_to_notion(date_str: str, time_display: str, transcript: str) -> None:
    entry = f"{time_display}: {transcript}"

    # Both the lookup AND the mutation must be inside the lock — otherwise a
    # second invocation could query the page before the first appended its
    # heading and would create a duplicate one.
    with notion_lock():
        page_id = find_daily_note(date_str)

        if page_id:
            print(f"Found daily note: {page_id}")
            blocks = get_page_blocks(page_id)
            heading_id = find_heading_block(blocks)

            if heading_id:
                print("Inserting under existing heading...")
                insert_after_block(page_id, heading_id, entry)
            else:
                print("Appending new heading...")
                append_blocks(page_id, [make_heading_3(HEADING), make_paragraph(entry)])
        else:
            print(f"No daily note for {date_str}, creating fallback...")
            create_fallback_note(date_str, time_display, transcript)


# ── Obsidian backend ───────────────────────────────────────────────────────────


def find_open_vault() -> Path:
    """Return the path of the currently open Obsidian vault.

    Reads ~/Library/Application Support/obsidian/obsidian.json and picks the
    vault whose ``open`` flag is true. When the recorded path is an iCloud
    container root that holds a nested vault (i.e. exactly one immediate
    subdirectory contains its own .obsidian folder), we resolve to that
    subdirectory instead — this handles setups where Obsidian's entry points
    at the iCloud Drive root while the actual vault lives one level deeper.
    """
    if not OBSIDIAN_JSON.exists():
        raise RuntimeError(f"Obsidian config not found at {OBSIDIAN_JSON}")

    data = json.loads(OBSIDIAN_JSON.read_text())
    vaults = data.get("vaults", {})
    base: Optional[Path] = None
    for vault in vaults.values():
        if vault.get("open"):
            base = Path(vault["path"])
            break

    if base is None:
        raise RuntimeError(
            "No open Obsidian vault found in obsidian.json. "
            "Open a vault in Obsidian and try again."
        )

    # If exactly one immediate subdirectory has its own .obsidian folder,
    # that subdirectory is the real vault root (common with iCloud setups).
    nested = [
        child for child in base.iterdir()
        if child.is_dir() and (child / ".obsidian").is_dir()
    ]
    if len(nested) == 1:
        return nested[0]

    return base


def append_to_daily_note(vault: Path, date_str: str, entry: str, subdir: Path) -> Path:
    """Append ``entry`` to <vault>/<subdir>/<date_str>.md.

    Creates the file (and any missing parent directories) if needed, then
    appends a markdown bullet. A file-level lock serializes concurrent writes
    so two recordings finishing at the same time don't interleave their output.
    """
    note_dir = vault / subdir
    note_dir.mkdir(parents=True, exist_ok=True)
    note_path = note_dir / f"{date_str}.md"

    with open(OBSIDIAN_LOCK_FILE, "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            with open(note_path, "a") as f:
                f.write(f"- {entry}\n")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    return note_path


def write_to_obsidian(date_str: str, time_display: str, transcript: str, subdir: Path) -> None:
    entry = f"{time_display}: {transcript}"
    vault = find_open_vault()
    print(f"Vault: {vault}")
    note_path = append_to_daily_note(vault, date_str, entry, subdir)
    print(f"Saved to {note_path}")


# ── Main ──────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="Transcribe a Just Press Record .m4a and save it as a note."
    )
    parser.add_argument(
        "-d", "--destination",
        required=True,
        choices=("notion", "obsidian"),
        help="Where to save the transcript.",
    )
    parser.add_argument(
        "-p", "--path",
        metavar="SUBDIR",
        help="Obsidian only: transcriptions folder relative to vault root "
             "(default: vault root). Ignored for the notion destination.",
    )
    parser.add_argument("audio_file", help="Path to the .m4a file")
    args = parser.parse_args()

    audio_path = Path(args.audio_file)
    date_str = audio_path.parent.name           # e.g. 2026-04-07
    time_display = parse_time(audio_path.stem)  # e.g. 8:08 AM

    print(f"Transcribing {audio_path.name}...")
    transcript = transcribe(audio_path)
    print(f"Transcript: {transcript[:80]}{'...' if len(transcript) > 80 else ''}")

    if SMART_FORMAT:
        print(f"Smart formatting via Ollama ({OLLAMA_MODEL})...")
        transcript = clean_and_format_transcript(transcript)

    if args.destination == "notion":
        write_to_notion(date_str, time_display, transcript)
    else:
        subdir = Path(args.path) if args.path else Path(".")
        write_to_obsidian(date_str, time_display, transcript, subdir)

    print("Done.")


if __name__ == "__main__":
    main()
