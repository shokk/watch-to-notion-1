#!/usr/bin/env python3
"""
jpr-to-obsidian.py — Transcribe a Just Press Record .m4a and append to an Obsidian daily note.

Usage: jpr-to-obsidian.py [-p <transcriptions-subdir>] <path-to-m4a>

  -p  Path of the transcriptions folder relative to the vault root.

Configuration: reads from .env in the same directory as this script.
Optional: WHISPER_MODEL (default: "mlx-community/whisper-large-v3-turbo")

The target vault is whichever vault is currently open in Obsidian, as recorded
in ~/Library/Application Support/obsidian/obsidian.json.
"""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv

# ── Config ────────────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(SCRIPT_DIR / ".env")

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
LOCK_FILE = Path.home() / ".jpr-obsidian.lock"
OBSIDIAN_JSON = Path.home() / "Library" / "Application Support" / "obsidian" / "obsidian.json"


# ── Vault discovery ───────────────────────────────────────────────────────────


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
    base: Path | None = None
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


# ── Transcription ─────────────────────────────────────────────────────────────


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


# ── Time parsing ──────────────────────────────────────────────────────────────


def parse_time(filename_stem: str) -> str:
    """Convert Just Press Record filename '21-44-23' → '9:44 PM'."""
    parts = filename_stem.split("-")
    hour, minute = int(parts[0]), parts[1]
    ampm = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute} {ampm}"


# ── Obsidian helpers ──────────────────────────────────────────────────────────


def append_to_daily_note(vault: Path, date_str: str, entry: str, subdir: Path):
    """Append ``entry`` to <vault>/<subdir>/<date_str>.md.

    Creates the file (and any missing parent directories) if needed, then
    appends a markdown bullet. A file-level lock serializes concurrent writes
    so two recordings finishing at the same time don't interleave their output.
    """
    note_dir = vault / subdir
    note_dir.mkdir(parents=True, exist_ok=True)
    note_path = note_dir / f"{date_str}.md"

    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            with open(note_path, "a") as f:
                f.write(f"- {entry}\n")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    return note_path


# ── Main ──────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="Transcribe a Just Press Record .m4a and append to an Obsidian daily note."
    )
    parser.add_argument(
        "-p", "--path",
        metavar="SUBDIR",
        help="Transcriptions folder relative to vault root (default: vault root)",
    )
    parser.add_argument("audio_file", help="Path to the .m4a file")
    args = parser.parse_args()

    subdir = Path(args.path) if args.path else Path(".")

    audio_path = Path(args.audio_file)
    date_str = audio_path.parent.name           # e.g. 2026-04-07
    time_display = parse_time(audio_path.stem)  # e.g. 8:08 AM

    print(f"Transcribing {audio_path.name}...")
    transcript = transcribe(audio_path)
    print(f"Transcript: {transcript[:80]}{'...' if len(transcript) > 80 else ''}")

    vault = find_open_vault()
    print(f"Vault: {vault}")

    entry = f"{time_display}: {transcript}"
    note_path = append_to_daily_note(vault, date_str, entry, subdir)
    print(f"Saved to {note_path}")
    print("Done.")


if __name__ == "__main__":
    main()
