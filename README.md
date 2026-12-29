# StreamDL - Video Stream Downloader (Browser Extension + Local Server)

A modern, robust personal media archiving solution that captures video streams directly from websites, queues them in a local Python server, and downloads the best quality versions using `yt-dlp` and `ffmpeg`.

---

## Architecture Overview

```
┌────────────────────────────────────────────────────────┐
│                   BROWSER EXTENSION                    │
│  - Network Request Sniffer (.m3u8, .mpd, mp4)          │
│  - Master Playlist Prioritization                      │
│  - Clean Popup UI (Quality & Format Selection)         │
└──────────────────────────┬─────────────────────────────┘
                           │ HTTP POST /api/download
                           │ (with URL, Referer, Quality)
                           ▼
┌────────────────────────────────────────────────────────┐
│               LOCAL PYTHON SERVER (FastAPI)              │
│                 http://localhost:7921                  │
│  - REST API & Web Dashboard Host                       │
│  - Configurable Concurrency Manager (e.g. 1-20 max)    │
│  - FIFO Queue: Parallel downloads with auto-dispatch   │
│  - yt-dlp Engine with Real-time Progress Hooks         │
└──────────────────────────┬─────────────────────────────┘
                           │ Merges best video + audio
                           ▼
┌────────────────────────────────────────────────────────┐
│                 STORAGE / FILE SYSTEM                  │
│  - Saved to ~/Downloads/VideoDL (Configurable)         │
│  - High quality MP4, MKV, or MP3 files                 │
└────────────────────────────────────────────────────────┘
```

---

## Features

- **Smart Stream Sniffing**: Automatically captures HLS (`.m3u8`), DASH (`.mpd`), and direct video files (`.mp4`, `.webm`) playing on any website.
- **Detection Before Play**: Embedded player frames (such as `<iframe src="https://host/e/abc123" allowfullscreen>`, including lazy-loaded `data-src` frames) are listed as soon as the page loads, so the player page can be sent to yt-dlp without pressing play. Sources a player is set up with through JW Player, video.js, flowplayer or Clappr are captured from the setup call, before the player requests them. Once a stream from an embedded player is captured, it replaces that player's page in the list. A configured source is listed only if its URL or declared type names a stream (HLS, DASH, MP4 or WebM). Capturing player setup needs Chrome 111+ or Firefox 128+; older browsers still get embed listing.
- **Site Download Buttons**: Download buttons that hold a file's address are listed as soon as the page loads, named by the button's text. They can be ordinary links, such as `<a href="/dload/.../clip-720p.mp4">MP4 (720p, h264, 578.22 MB)</a>`, or elements such as `<span class="download-link" data-href="https://site/get_file/.../clip_720p.mp4/?download=true">MP4 720p, 73.54 Mb</span>`. Only addresses of stream files (`.mp4`, `.webm`, `.m3u8`, `.mpd`) count, and an ordinary link must also look like a download: it has a `download` attribute, mentions "download" in its text or address, states a quality or size, or sits in a part of the page named for downloads. These links come first in the popup, highest quality first and previews last. A size the button states (such as `72.33 Mb`, read as 1024-based megabytes) is sent along as a rough estimate, so the dashboard shows a size right away; it ranks below every other size source, is replaced as soon as a better one is found, and is never counted as a measured size in disk-space checks. Files like these are often served only to the signed-in browser, so when you queue one that points at the same host as the page (`www.example.com` and `www.example.com`, not `cdn.example.com`), the browser's current cookies for that address are read from the tab's own cookie store (private windows and Firefox containers keep their own) and sent along, exactly as the browser would send them. Firefox with first-party isolation (`privacy.firstparty.isolate`) does not hand them over; there the link is queued without cookies.
- **Every Quality a Player Offers**: When a page's video lists its qualities as labelled sources, such as `<source src="clip_720p.mp4" title="720p">` (as Fluid Player needs for its quality menu), or its player is set up with labelled sources, such as `{ file: "clip_720p.mp4", label: "720p" }` in JW Player, video.js, flowplayer or Clappr, each one is listed as soon as the page loads, highest first, so you can download any of them without switching the player.
- **Master Playlist Prioritization**: Intelligently pinpoints master playlists (`master.m3u8`, `playlist.m3u8`) so `yt-dlp` receives the full adaptive manifest and selects the highest resolution/bitrate available.
- **One Video per Task**: A link that leads to several videos (a playlist, a channel, or a page with more than one) fails with a message instead of saving only the first; add each video's own link instead. A link that names both a video and a playlist, such as `watch?v=...&list=...`, downloads just that video.
- **Concurrent Downloads with Queuing**: Configure how many downloads run in parallel (default: 3). Additional items enter the queue and start automatically as slots free up.
- **Pause and Resume**: Pause queued or running tasks from the dashboard. Paused downloads keep their partial files and release their slot once the worker stops. Resume returns the task to the end of the queue, so it waits for a free global and provider slot like any queued task. Sources without resume support restart the download. Pausing waits for the next download checkpoint. Once everything is downloaded and the file is being merged, remuxed or converted, a task can no longer be paused, only cancelled; a pause requested just before that point lets the task complete. A resume requested while the worker is still stopping re-queues the task as soon as the old worker exits. **Start now** on a queued task starts it immediately, bypassing global and provider concurrency limits; it may temporarily exceed those limits. Paused tasks remain in the Active tab and can still be cancelled.
- **Queue Order**: Queued tasks start in the order shown. When more than one task is queued, each queued card has Move to top, Move up, Move down and Move to bottom buttons. These count queued tasks only: running and finished tasks keep their places. A task moved to the top gets the next free slot its provider's limit allows; use **Start now** to run it immediately instead. New, resumed and retried tasks join at the end of the queue.
- **Only Finished Files in the Download Folder**: Unfinished files (`.part`, fragments, separate video/audio streams such as `name.f137.mp4`, and `name.temp.mp4` merge outputs) are kept in a `.streamdl-incomplete` subfolder. Each download is moved into the download folder in one step once it is complete, so anything you see there is safe to copy. The subfolder is removed when it is empty and nothing is downloading; paused and failed downloads keep their partial files there so Resume and Retry can continue. A task only completes if its file is really there; if another program, such as antivirus software, removed it, the task fails and can be retried.
- **Real Extension for `.vid` Files**: A direct link ending in `.vid` does not say which video format it holds. The finished file is named after its content instead (`.mp4`, `.ts`, `.mkv`, ...), so players and Open File accept it. The same goes for direct links with no known extension, which would otherwise be saved as `.unknown_video`. The name stays as it was if the format is not recognized or a file with the new name already exists.
- **Duplicate Downloads**: A link that is already queued, paused or downloading under the same title is refused. If it has already finished, the dashboard and the extension popup say so and offer **Download again**, which saves a second file with a number after its name. They ask only while the finished task is listed, its file is still where it was saved, and the title, quality and format are the same. The list is not kept across server restarts, and a site that gives out a new link on every visit is not recognized.
- **Retry Failed Downloads**: Failed tasks show a Retry button that re-queues the same task at the end of the queue. The retry waits for a free slot like any queued task, keeps the original output filename and partial files so sources with range support continue where they stopped, and is refused while an equivalent task (same title and URL) or the same filename is already active.
- **No Mixed or Damaged Files**: Before a partial file is continued (Resume, Retry or an automatic resume), a small sample of the saved data (up to 16 KB per stream) is requested again and compared. If the page now leads to a different stream, the download starts over instead of joining the two; a new signed link to the same stream continues where it stopped. An HLS or DASH segment answered with a text or HTML page, such as "link expired", is retried like any failed segment and then fails the task. A direct MP4 file that is unfinished on the site itself, so that no player can open it or it stops partway, fails the task too; retry it later.
- **Playable-Length Checks**: With ffmpeg installed (it includes ffprobe), the finished download is read once to see how long it really plays. A direct MP4, MKV, WebM or FLV file that ends before its own header says fails the task, and so does a merge or conversion that comes out shorter than its source, such as an MP3 made from damaged audio. A download that may be short on purpose completes with a warning on its card: it is shorter than the site says, its picture and sound differ in length by more than about 5 seconds, or a part in the middle is missing. Videos of still images, such as music with a cover, are not compared this way. Differences of a few seconds are ignored. Reading a large file takes a few extra seconds.
- **Damaged-Data Check (optional)**: Turn on **Check Downloads for Damaged Data** in Settings to have ffmpeg decode every finished download, which finds data that was overwritten or garbled inside a file of the right size and length. The download still completes, with a warning on its card, because the damage is usually in the site's own copy and most of the video plays; the card also says so if the check could not run, for example without ffmpeg. The check runs at a low CPU priority, so downloads and other programs go first. It is off by default because it is slow: a long video can take several minutes, during which the card shows the percentage checked (or a moving bar if the length is unknown, for example without ffprobe) and the task keeps its download slot (not its provider's) and can still be cancelled.
- **Warnings Tab**: Completed downloads whose card shows a warning (possibly damaged, incomplete or not checked) are also listed under **Warnings**, with their number on the tab. Clear Finished removes them from the list like any completed download; the files stay.
- **Disk-Space Checks**: The dashboard shows free space in the download folder, turning red once it falls below the configured reserve. Below it, the tile shows roughly how much more disk space all unfinished tasks (queued, running and paused) need, plus how many have no known size, in amber when that would not fit in the free space above the reserve. This counts disk space, not bytes still to transfer: a failed or paused task keeps its partial file, so whether the source can resume or the download starts over, it needs only the rest of its size. Before a download starts, its size is estimated from the selected formats, counting the temporary second copy that merging video and audio or remuxing HLS needs. If that, plus the reserve, does not fit in the free space not already set aside for other running downloads, the task fails with a "Not enough disk space" message and nothing is downloaded. When the size is unknown, the download only has to leave the reserve free. Running downloads re-check every 2 seconds and stop if free space drops below the reserve. Partial files are kept, so Retry resumes once space is freed.
- **Stream Type on Each Task**: Each task shows a small badge for how it is delivered: **HLS** or **DASH** (fragmented streams, which *Parallel Fragments per Download* speeds up) or **File** (one direct file, no fragments). The type is guessed from the link's extension (`.m3u8`, `.mpd`, `.mp4`, ...) when the task is queued, then replaced by the format yt-dlp actually picks once it has looked the source up. Page links show no badge until then.
- **Modern Web Dashboard**: Real-time progress tracking, live download speed, ETA, progress bars, cancellation, download history, and settings at `http://localhost:7921`. While ffmpeg merges a finished download or converts it to MP3 or MKV, the bar shows how far that step is (or moves if that is unknown, for example without ffprobe).
- **Referer & Header Passing**: Automatically passes the browser's `Referer`, `User-Agent` and `Accept-Language` headers, including for streams you queue before pressing play, to prevent HTTP 403 Forbidden errors from CDN token checkers.
- **Quality & Format Controls**: Download in Best Available, 2160p 4K, 1440p QHD, 1080p FHD, 720p HD, 480p SD, or extract pure audio as MP3. Choosing Audio or the MP3 format does the same thing: the file is an MP3 of the sound, whatever the other field says. A resolution preset picks the best version up to that size, or the smallest one above it if the site offers nothing smaller. Portrait videos count by their width, so 720x1280 is 720p. Choosing MKV puts any video into an MKV file without re-encoding, which needs ffmpeg; a file ffmpeg cannot convert keeps its original format. Choosing MP4 applies when separate video and audio are merged; other files keep the format the site uses.
- **Streaming Provider Mapping**: Map rotating CDN domains to custom provider concurrency limits directly from the dashboard via the quick `+` button next to detected domains.
- **1-Click Folder & File Access**: Direct buttons to open the download folder in your file manager (Explorer, Finder, or the Linux default via `xdg-open`) or play the completed media file in its default app.

---

## Getting Started

### Prerequisites
- **[uv](https://docs.astral.sh/uv/)** (required). Windows: `winget install --id=astral-sh.uv -e`. macOS: `brew install uv`. Linux/macOS without Homebrew: `curl -LsSf https://astral.sh/uv/install.sh | sh`. You don't need to install Python separately: uv downloads a suitable interpreter (3.13 or newer) if none is installed.
- **ffmpeg** (Used for merging video and audio streams, saving videos as MKV and converting audio to MP3). Windows: `winget install --id=Gyan.FFmpeg -e`. macOS: `brew install ffmpeg`. Debian/Ubuntu: `sudo apt install ffmpeg`.

---

### Step 1: Set Up & Start the Server

#### Windows

We provide automated 1-click Windows batch scripts:

1. **Initial Setup (One-time)**:
   Double-click `setup.bat` or run:
   ```powershell
   .\setup.bat
   ```
   *This automatically creates the `.venv` virtual environment and installs `fastapi`, `uvicorn`, `pydantic`, `jinja2`, `yt-dlp`, and `pycryptodomex`, plus Deno, the JavaScript runtime `yt-dlp` needs for full YouTube support (about 100 MB). Deno has no build for Windows on ARM, so it is left out there.*
   Setup needs `uv` on `PATH`. It installs the exact versions pinned in `uv.lock` (`uv sync --locked`), then upgrades `yt-dlp` to its newest release, because sites change often; re-run `setup.bat` to pick up a new yt-dlp.

   To also install the test, lint and type-check tools (pytest, httpx2, Playwright with Chromium and Firefox, ruff, pyrefly), run `.\setup.bat --dev`.

2. **Start the Local Server**:
   Double-click `run_server.bat` or run:
   ```powershell
   .\run_server.bat
   ```
   *The server starts listening on `http://localhost:7921`.*

3. Open your browser and navigate to:
   **[http://localhost:7921](http://localhost:7921)** to view the Web UI dashboard.

Console logging uses `INFO` by default. Download progress is shown only in the Web UI, never as
per-update console lines, even in debug mode. To get detailed server and yt-dlp diagnostics, turn on
**Debug Logging** in the dashboard's Settings and save: it takes effect at once, without a restart,
and stays on across restarts until you turn it off. Downloads already running keep their current
level of yt-dlp detail; downloads started after the save follow the new setting.

To force debug logging on for one run instead, set `VIDEO_DL_DEBUG=1` before starting the server
(or run `run_server_debug.bat`). While it is set, the Settings toggle is shown on and cannot be changed:

```powershell
$env:VIDEO_DL_DEBUG = "1"
.\run_server.bat
```

Set `$env:VIDEO_DL_DEBUG = "0"` and restart the server to give control back to the Settings toggle.

To share a log, for example in a bug report, click **Copy Redacted Log** in Settings. It copies the latest
5000 log entries since the server started, redacted even if the console is not, so it also covers a
problem that already happened. Debug details are included only for the time debug logging was on.

To redact the console itself, turn on **Redact Logs for Sharing** in Settings and save. Lines the console
showed before that are not changed.

In both, websites, video IDs, titles, file names, provider names, your home folder
and the download folder are replaced with aliases such as `site-3fa2c1`; link tokens and cookie values
are never logged, with or without it. The same value keeps the same alias until the server restarts, so
requests can still be compared. Skim the result
before posting it: text a site or yt-dlp words in an unexpected way can still name something.

#### macOS and Linux

There are no shell wrappers; run the same steps as `setup.bat` and `run_server.bat` from the project folder:

```bash
# One-time setup: locked dependencies, then the newest yt-dlp (re-run the second line to update it)
uv sync --locked --no-dev
uv pip install --upgrade-package yt-dlp -r pyproject.toml

# Start the server on http://localhost:7921
.venv/bin/python run_server.py
```

Start the server with `.venv/bin/python` rather than `uv run`: `uv run` re-syncs the environment and would downgrade yt-dlp to the version pinned in `uv.lock`. Use `uv sync --locked` (without `--no-dev`) to also install the development tools.

Deno has no build for Alpine and other musl-based Linux systems, so leave it out there. Everything works but YouTube, which `yt-dlp` then supports only in part:

```bash
uv sync --locked --no-dev --no-install-package deno
uv pip install --upgrade "yt-dlp[default]"
```

For detailed diagnostics, start it with `VIDEO_DL_DEBUG=1 .venv/bin/python run_server.py`.

---

### Step 2: Install the Browser Extension

StreamDL supports **Google Chrome, Microsoft Edge, Brave, Opera**, and **Mozilla Firefox**.

#### For Chromium Browsers (Chrome, Edge, Brave, Opera):
1. Open your browser and go to `chrome://extensions` (or `edge://extensions`).
2. Enable **Developer mode** using the toggle switch in the top-right corner.
3. Click **Load unpacked** in the top-left corner.
4. Select the `extension` folder inside your StreamDL project folder (for example `C:\path\to\StreamDL\extension` or `~/StreamDL/extension`).
5. Pin the **StreamDL** icon to your browser toolbar.

#### For Mozilla Firefox:
1. Open Firefox and navigate to `about:debugging#/runtime/this-firefox`.
2. Click **Load Temporary Add-on...**.
3. In the file dialog, open the `extension` folder inside your StreamDL project folder and select `manifest.json`.
4. Pin the **StreamDL** icon to your browser toolbar.

---

## How to Use

### Method 1: Using the Browser Extension (Recommended)
1. Navigate to any website containing video (e.g. streaming site, video player, news article).
2. Play or start buffering the video. Embedded players and a site's own download buttons are listed without playing.
3. Click the **StreamDL** extension icon in your browser toolbar.
   - The popup displays the detected stream (highlighting master playlists with a star badge).
   - Choose your preferred **Quality** (Default: *Best Quality*) and **Format** (*MP4*). A single video file has only its own resolution, so for one the popup offers *Original Quality* or audio; if the page lists its other qualities, pick one under **Available Streams**.
   - Click **Download Stream**.
   - If no stream is detected, or the detected one does not work, open **Other download options** and click **Download Page URL** to let yt-dlp look for the video on the page itself. While a single video file is selected, this option has a quality field of its own.
4. You can immediately browse to another website and repeat! The local server will download up to your concurrent limit and queue any extra tasks automatically.

### Method 2: Via the Web Dashboard
1. Go to `http://localhost:7921`.
2. Paste any video URL (YouTube, Vimeo, Twitter, direct `.m3u8` link, etc.) into the **Add Download** input box.
3. Click **Download**.

---

## Configuration & Settings

Click the **Settings** gear icon in the Web UI (`http://localhost:7921`) to customize:
- **Max Concurrent Downloads**: Slider from 1 to 20 (changes take effect immediately for queued items).
- **Parallel Fragments per Download**: Slider from 1 to 16 for yt-dlp's `concurrent_fragment_downloads` (HLS/DASH segments fetched at once per video). Defaults to 1; raise it to speed up HLS, lower it if a CDN starts returning 403/429 errors.
- **Streaming Providers & Domain Patterns**: Add custom providers, wildcard CDN patterns, and per-provider concurrency limits, or map unconfigured domains directly using the `+` button next to the domain. Each provider's optional **Fragments** value (`max_fragments`, 1 to 16) replaces the global *Parallel Fragments per Download* for that provider's downloads; leave it blank to use the global value. Likewise, leave a provider's **Max Limit** blank to use *Default Max Concurrent per Provider*, so it follows later changes to that default. A download stops counting against its provider's limit once it is post-processing (merging video and audio, remuxing HLS or converting to MP3), since that sends the provider no requests, so the provider's next download can start meanwhile; it keeps its *Max Concurrent Downloads* slot until it finishes. A provider's optional **Delay (ms)** (`request_delay_ms`, 0 to 10000) is the least time between requests to one host, shared by all of that provider's downloads and size checks; raise it (for example to 300–1000) for hosts that answer HTTP 429 even with one download and one fragment, and leave it blank for no delay.
- **Automatic 429 Cooldown**: When a host answers HTTP 429 (Too Many Requests), every request to that host, from every download, waits until a cooldown ends: the time the host's `Retry-After` header asks for, or else 60 seconds, doubled for each further 429 in a row up to 10 minutes. Many anti-bot services block by IP address, so retrying from several downloads at once would only keep the block in place. The task shows *Rate limited* with the time left, and Cancel or Pause stops the wait at once. Size lookups for that provider's queued tasks also wait, until a minute after the cooldown ends, so the downloads get the host first; a lookup already running gives up its slot and runs again later.
- **Automatic Retry on Server Errors**: When a site answers HTTP 5xx (such as 503 Service Unavailable) while a download's metadata is being read, the task tries again up to 4 times, after 1, 2, 4 and 8 seconds, or later if the `Retry-After` header asks for it (up to 60 seconds per wait). Only that task waits, and Cancel or Pause stops the wait at once.
- **Download Destination Folder**: Custom path on your computer (defaults to `~/Downloads/VideoDL`).
- **Minimum Free Space (MB)**: Free space every download must leave in the download folder (`min_free_space_mb`, 0 to 1048576, default 500). Set 0 to disable the reserve; downloads whose estimated size does not fit are still refused.
- **Check Downloads for Damaged Data**: Decode every finished download with ffmpeg and warn about damage (`deep_verify`, default `false`). Slow; applies to downloads that start after you save.
- **Default Quality & Format**: Preferred preset for new downloads.

Settings are saved in `settings.json`. If you edit it by hand, invalid values are replaced with their defaults (or clamped to their allowed range) when the server loads it. The server always listens on port 7921 (`SERVER_PORT` in `server/config.py`); it is not a setting.

---

## Project Structure

```
StreamDL/
├── .venv/                      # Python virtual environment
├── pyproject.toml              # Dependencies, dev tooling group, pytest & pyrefly config
├── uv.lock                     # Locked dependency versions (source of truth)
├── setup.bat                   # 1-click setup with uv (`--dev` adds test tooling)
├── run_server.bat              # 1-click server launch script
├── run_server.py               # Server entry point
├── settings.json               # Persisted user settings
│
├── server/                     # Local FastAPI Server
│   ├── app.py                  # REST API & static routes
│   ├── config.py               # Settings loader & provider matcher
│   ├── downloader.py           # Thread-safe queue dispatcher & public facade
│   ├── engine.py               # Runs a download with yt-dlp: retries, resumes & reports the outcome
│   ├── ydl_options.py          # yt-dlp options for a task: format, headers, cookies & retries
│   ├── task.py                 # DownloadTask model & progress state
│   ├── progress.py             # Applies yt-dlp progress and post-processor calls to a task
│   ├── cleanup.py              # Windows handle release & temp file cleanup
│   ├── diskspace.py            # Free-space probing, size estimates & admission checks
│   ├── size_probe.py           # Size lookup for queued downloads, without downloading
│   ├── errors.py               # Error classification (disk full, TLS, resumable, ...)
│   ├── remux.py                # MKV container for finished downloads
│   ├── queue_view.py           # Queue counters & snapshot for /api/status, /api/queue & events
│   ├── resolvers.py            # Generic resolver registry & TLS-policy URL opener
│   ├── providers/              # Host-specific resolvers (e.g. doodstream.py)
│   ├── file_type.py            # Tells media from other files by their first bytes
│   ├── hosts.py                # Origins, registrable domains & provider host patterns
│   ├── utils.py                # Pure formatting & filename sanitation utils
│   ├── version.py              # App version, read from pyproject.toml
│   ├── static/
│   │   ├── css/style.css       # Modern dark glassmorphic dashboard CSS
│   │   └── js/                 # Native ES modules (no build step)
│   │       ├── app.js          # Dashboard initialization and wiring
│   │       ├── queue.js        # EventSource subscription and explicit refresh serialization
│   │       ├── tasks-view.js   # Stats, filters, and DOM reconciliation of the task list
│   │       ├── task-card.js    # Markup of a task card
│   │       ├── download-actions.js # Download forms and task controls
│   │       ├── settings.js     # Settings and provider-list editor
│   │       ├── settings-api.js # Load and save /api/settings (one client for both dialogs)
│   │       ├── provider-mapping.js # Quick provider mapping dialog
│   │       └── ui.js           # Escaping, URL sanitation, and notifications
│   └── templates/
│       └── index.html          # Dashboard HTML template
│
├── extension/                  # Cross-Browser WebExtension (Chrome, Edge, Firefox, Brave)
│   ├── manifest.json           # Manifest V3 configuration (dual Chromium + Firefox MV3)
│   ├── background.js           # Network request sniffer & queue client
│   ├── content.js              # DOM media, embedded player & download button scanner
│   ├── page_hooks.js           # Player setup hooks (runs in the page's own world)
│   ├── utils.js                # Shared stream analysis, header derivation & storage utils
│   ├── icons/                  # 16px, 32px, 48px, 128px icons
│   └── popup/
│       ├── popup.html          # Extension popup UI
│       ├── popup.css           # Modern popup styling
│       └── popup.js            # Popup controller & server health check
│
└── tests/                      # Automated test suite (pytest + Playwright)
    ├── conftest.py             # Test isolation & environment fixtures
    ├── fixtures.py             # Shared mock data & test helpers
    ├── extension/              # Browser extension test suite
    │   ├── test_manifest.py    # Manifest V3 & cross-browser compatibility tests
    │   ├── test_utils.py       # Extension JS utility & stream analysis tests (Playwright)
    │   └── test_real_extension.py # The unpacked extension in real Chromium and Firefox
    └── server/                 # Local server unit & integration tests
        ├── test_server.py      # REST API endpoint tests
        ├── test_concurrency.py # Concurrency limit & queue dispatcher tests
        ├── test_duplicate_tasks.py # URL normalization & deduplication tests
        ├── test_headers.py     # Request header building & origin derivation tests
        ├── test_mock_downloader.py # Queue state machine & download lifecycle tests
        ├── test_providers.py   # Domain pattern matching & concurrency tests
        ├── test_remote_control_php.py # Video host & resolver tests
        ├── test_cancellation_cleanup.py # Handle release & temp file cleanup tests
        └── test_live_download.py # Real HLS stream download test (live mark)
```

---

## Testing

StreamDL includes a comprehensive test suite covering the local FastAPI server, concurrency dispatcher, cancellation cleanup, and the browser extension.

Install the development tooling first with `.\setup.bat --dev` (or `uv sync --locked` followed by `uv run playwright install chromium firefox`), then run the test suite using pytest. The same `uv run` commands work on Windows, macOS and Linux. `tests/extension/test_real_extension.py` loads the unpacked extension into real Chromium and Firefox; where Playwright's Firefox is not installed, its Firefox half is skipped:

```powershell
# Run all fast unit and integration tests (900+ tests)
uv run pytest

# Run browser extension unit tests (headless Playwright)
uv run pytest tests/extension/

# Run server-side unit tests
uv run pytest tests/server/

# Tests run in parallel across CPU cores (pytest-xdist); run serially for pdb or -s output
uv run pytest -n 0 tests/server/test_concurrency.py

# Lint and type-check
uv run ruff check .
uv run pyrefly check
```

### Updating dependencies

`pyproject.toml` declares the dependencies and `uv.lock` pins them. After changing `pyproject.toml`, regenerate the lock and commit both files:

```powershell
uv lock                      # or: uv lock --upgrade-package yt-dlp
```

---

## Privacy Policy

StreamDL is built with a strict **local-first, privacy-by-design** philosophy:

- **100% Local Execution**: All stream sniffing, format analysis, and video downloads occur entirely on your machine.
- **Zero Telemetry**: No analytics, tracking beacons, error reports, or telemetry data are collected or sent to any remote server.
- **Direct Connection Only**: The browser extension communicates strictly with your local Python server at `http://localhost:7921`. Stream downloads are fetched directly by `yt-dlp` from the media provider's CDN—no intermediary proxy or cloud relay is ever used.
- **Minimal Permissions**: Extension permissions (`webRequest`, `storage`, `activeTab`, `tabs`, `cookies`) are used exclusively for core functionality on your local computer. Cookies are read only for a site download link you queue, and go only to your local server.

For complete details, see the full [Privacy Policy](PRIVACY.md).

---

## License

This project is licensed under the [MIT License](LICENSE). The bundled dashboard fonts (`server/static/fonts`) are licensed under the SIL Open Font License.



## HTTP API and live queue

The local server uses FastAPI (0.135 or later), Pydantic v2, explicit Jinja2 templates, and Uvicorn. The existing `run_server.py`, `run_server.bat`, and `setup.bat` entry points remain supported. Install dependencies with `.\setup.bat` (or `uv sync --no-dev`).

Open `/docs` for interactive OpenAPI documentation, `/redoc` for the reference, or `/openapi.json` for the machine-readable contract. Existing REST routes and the `/download` alias retain their success envelopes and domain-error responses. Invalid request fields now return FastAPI's standard HTTP 422 `detail` response. Settings updates are partial: omitted fields retain their saved values. Quality choices are `best`, `2160p`, `1440p`, `1080p`, `720p`, `480p`, and `audio`; formats are `mp4`, `mkv`, and `mp3`. A download request that omits `quality` or `format` uses the saved `default_quality` and `default_format`. Quality `audio` and format `mp3` each mean an MP3 of the sound, so a request with either one is queued as `audio` and `mp3`; a saved default of `audio` or `mp3` does not apply to a request that chooses a video quality or format. With `warn_if_downloaded: true`, a download request whose file already exists from a listed completed task with the same URL, title, quality and format is answered with HTTP 409 and `already_downloaded: true`; send it again without the field to download anyway. Concurrency limits range from 1 to 20 (a provider's `max_concurrent` may be `null` to inherit `max_concurrent_per_provider`), `concurrent_fragment_downloads` and a provider's optional `max_fragments` from 1 to 16 (`null` inherits the global value), a provider's optional `request_delay_ms` from 0 to 10000 (`null` or 0 for no delay), `min_free_space_mb` from 0 to 1048576, and TLS modes are `auto`, `strict`, and `permissive`. Legacy `tls_verify` and `check_certificate` settings are accepted.

`GET /api/events` streams named `queue` SSE events whose JSON is identical to `GET /api/queue`. Each connection starts with a fresh snapshot, then receives changed snapshots sampled every 250 ms while clients are connected. Slow subscribers retain only the newest pending snapshot. Idle connections receive a comment heartbeat every 15 seconds, with a 3-second reconnect hint. Events have no history or replay IDs; reconnecting gets current state. Responses disable caching and proxy buffering.

`GET /api/queue` (and therefore each SSE snapshot) and `GET /api/status` include a `disk` object describing the download folder's filesystem: `path`, `free_bytes`, `total_bytes`, `free_str`, `total_str`, `used_percent`, `min_free_bytes`, `min_free_str`, and `low` (free space below the reserve). Readings are reused for up to 2 seconds. `disk` is `null` when free space cannot be read. Both also include `remaining_bytes`, `remaining_size_str` and `remaining_unknown_count`: the estimated extra disk space unfinished tasks still need, and how many of them have no known size.

The dashboard maintains one EventSource, shows Connecting/Reconnecting/Connected, and keeps the last queue visible during disconnection. Action-triggered refreshes remain available; stale refresh responses cannot overwrite newer live events. The dashboard closes its subscription when leaving the page and restores it on return.

Run one Uvicorn worker, with reload disabled, bound to `127.0.0.1`. Download state and subscribers are in memory and cannot be shared across workers. Manager startup belongs to application lifespan, so importing modules starts no threads. Shutdown blocks new dispatch/resume, requests pauses, and joins workers for at most five seconds total, retaining partial downloads. Unfinished workers are logged; queue state is not persisted across process restarts. Uvicorn also bounds graceful connection shutdown so an open SSE stream cannot prevent shutdown.
