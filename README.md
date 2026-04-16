# watch-to-notion

Automatically transcribe Apple Watch voice recordings and add them to your Notion daily notes.

## How it works

Record a voice memo on your Apple Watch using [Just Press Record](https://www.openplanetsoftware.com/just-press-record/). The recording syncs to your Mac via iCloud Drive. A file watcher detects the new `.m4a` file, transcribes it locally using [mlx-whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper) on Apple silicon, and inserts the timestamped transcript into your Notion daily note under a configurable heading. If no daily note exists for today, a standalone fallback page is created instead.

```
Apple Watch (Just Press Record)
        │
        ▼
   iCloud Drive sync
        │
        ▼
  jpr-watcher.sh ──── fswatch detects new .m4a
        │
        ▼
  jpr-transcribe.sh ── handles iCloud placeholders
        │
        ▼
  jpr-to-notion.py ─── mlx-whisper transcription
        │                + Notion API insertion
        ▼
  Notion Daily Note ── timestamped entry under
                       "On-the-Go Notes" heading
```

## Prerequisites

- **Mac with Apple silicon** (M1 or later) — required for mlx-whisper
- **Just Press Record** on Apple Watch or iPhone
- **iCloud Drive** enabled on your Mac (recordings sync automatically)
- **Homebrew** — [brew.sh](https://brew.sh)
- **Python 3.10+**
- **Notion account** with a Daily Notes database

## Installation

```bash
# Clone the repo
git clone https://github.com/johnvoorhees/watch-to-notion.git
cd watch-to-notion

# Install fswatch (file system watcher)
brew install fswatch

# Install Python dependencies
pip install mlx-whisper httpx python-dotenv

# Create your config file
cp .env.example .env
```

## Configuration

### 1. Create a Notion integration

1. Go to [notion.so/my-integrations](https://www.notion.so/my-integrations)
2. Click "New integration"
3. Give it a name (e.g. "Watch to Notion")
4. Copy the integration token

### 2. Share your databases with the integration

Open each database in Notion, click the `...` menu in the top-right corner, then "Connections" and add your integration.

### 3. Find your database IDs

Open a database as a full page in Notion and look at the URL:

```
https://www.notion.so/yourworkspace/abc123def456...?v=...
                                     ^^^^^^^^^^^^^^^^
                                     This is the database ID
```

Copy the 32-character hex string (you can include or omit the dashes).

### 4. Edit `.env`

```bash
NOTION_TOKEN=ntn_xxxxxxxxxxxx
DAILY_NOTES_DB=abc123def456...
FALLBACK_DB=abc123def456...
```

Optional settings (uncomment and edit in `.env` to override defaults):

- `HEADING` — the heading text under which transcripts appear (default: `On-the-Go Notes`)
- `WHISPER_MODEL` — the mlx-community Whisper model to use (default: `mlx-community/whisper-large-v3-turbo`)

## Running it

### Manual test

Test with a single file first to make sure everything is configured correctly:

```bash
./jpr-transcribe.sh "/path/to/some-recording.m4a"
```

Check `logs/jpr-transcribe.log` for output.

### Automatic via launchd

1. Edit `com.watch-to-notion.plist` — replace every instance of `YOUR_USERNAME` with your macOS username.

2. Copy the plist to your LaunchAgents folder:

```bash
cp com.watch-to-notion.plist ~/Library/LaunchAgents/
```

3. Load it:

```bash
launchctl load ~/Library/LaunchAgents/com.watch-to-notion.plist
```

The watcher starts immediately and restarts automatically if it stops. To check that it's running:

```bash
launchctl list | grep watch-to-notion
```

To stop it:

```bash
launchctl unload ~/Library/LaunchAgents/com.watch-to-notion.plist
```

## Daily Note format

Your Notion database needs a **Title** property whose value matches the date in `YYYY-MM-DD` format (e.g. `2026-04-15`). This is how the script finds today's daily note.

When a transcript is added, it appears as a timestamped paragraph under a **Heading 2** block matching your configured heading (default: "On-the-Go Notes"). If the heading doesn't exist yet, it's created automatically. Multiple recordings from the same day are inserted newest-first under the heading.

If no daily note exists for the current date, a standalone page is created in the fallback database with the title "On-the-Go Notes — 2026-04-15" (using your configured heading).

## Troubleshooting

### fswatch not found

If you see `fswatch: command not found`, make sure Homebrew's bin directory is in your PATH. The launchd plist includes `/opt/homebrew/bin` by default, but if you installed Homebrew elsewhere, edit the `PATH` in the plist.

### iCloud sync delay

Just Press Record recordings sync via iCloud Drive, which can take anywhere from a few seconds to a few minutes. The watcher script handles iCloud placeholder files (dataless files) by requesting a download and waiting for the data to arrive.

### Notion "object not found" error

This usually means your integration doesn't have access to the database. Open the database in Notion, click `...` > Connections, and make sure your integration is listed.

### mlx-whisper model download

The first transcription downloads the Whisper model (~3 GB). This is a one-time download — subsequent runs use the cached model. If it seems stuck, check your internet connection and try running `mlx_whisper --model mlx-community/whisper-large-v3-turbo /path/to/test.m4a` manually.

### Checking logs

All transcription output is logged to `logs/jpr-transcribe.log` in the project directory. The launchd watcher output goes to `logs/watcher.log`.

```bash
# Watch transcription logs in real time
tail -f logs/jpr-transcribe.log

# Check watcher logs
tail -f logs/watcher.log
```

## License

MIT — see [LICENSE](LICENSE) for details.
