#!/usr/bin/env python3
"""
jpr-to-notion.py — Transcribe a Just Press Record .m4a and save to Notion Daily Note.

Usage: jpr-to-notion.py <path-to-m4a>

Configuration: reads from .env in the same directory as this script.
Required: NOTION_TOKEN, DAILY_NOTES_DB, FALLBACK_DB
Optional: HEADING (default: "On-the-Go Notes"), WHISPER_MODEL (default: "mlx-community/whisper-large-v3-turbo")
"""

import fcntl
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

NOTION_TOKEN = os.environ["NOTION_TOKEN"]
DAILY_NOTES_DB = os.environ["DAILY_NOTES_DB"]
FALLBACK_DB = os.environ["FALLBACK_DB"]
HEADING = os.getenv("HEADING", "On-the-Go Notes")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
NOTION_VERSION = "2022-06-28"
LOCK_FILE = Path.home() / ".jpr-notion.lock"

# ── Notion helpers ────────────────────────────────────────────────────────────


def notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def find_daily_note(date_str: str) -> Optional[str]:
    """Return the page ID of today's daily note, or None."""
    resp = httpx.post(
        f"https://api.notion.com/v1/databases/{DAILY_NOTES_DB}/query",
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
    with open(LOCK_FILE, "w") as f:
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
            "parent": {"database_id": FALLBACK_DB},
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


# ── Transcription ─────────────────────────────────────────────────────────────


def transcribe(audio_path: Path) -> str:
    """Run mlx-whisper on ``audio_path`` and return the transcript text.

    mlx-whisper has no stdout-only mode — it writes the transcript to a
    sidecar file in ``--output-dir`` named after the input file's stem
    (e.g. ``07-06-01.m4a`` → ``07-06-01.txt``). We point it at a temp
    directory and read the resulting .txt back.
    """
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


# ── Time parsing ──────────────────────────────────────────────────────────────


def parse_time(filename_stem: str) -> str:
    """Convert Just Press Record filename '21-44-23' → '9:44 PM'."""
    parts = filename_stem.split("-")
    hour, minute = int(parts[0]), parts[1]
    ampm = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute} {ampm}"


# ── Main ──────────────────────────────────────────────────────────────────────


def main():
    if len(sys.argv) != 2:
        print("Usage: jpr-to-notion.py <path-to-m4a>", file=sys.stderr)
        sys.exit(1)

    audio_path = Path(sys.argv[1])
    date_str = audio_path.parent.name          # e.g. 2026-04-07
    time_display = parse_time(audio_path.stem)  # e.g. 8:08 AM

    print(f"Transcribing {audio_path.name}...")
    transcript = transcribe(audio_path)
    print(f"Transcript: {transcript[:80]}{'...' if len(transcript) > 80 else ''}")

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

    print("Done.")


if __name__ == "__main__":
    main()
