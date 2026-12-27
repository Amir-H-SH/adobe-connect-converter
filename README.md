<div align="center">

# Adobe Connect Downloader & Converter

**English** | [فارسی (Persian)](README.fa.md)

[![Release](https://img.shields.io/github/v/release/Amir-H-SH/adobe-connect-converter?display_name=tag)](https://github.com/Amir-H-SH/adobe-connect-converter/releases/latest)
[![CI & Build](https://github.com/Amir-H-SH/adobe-connect-converter/actions/workflows/release.yml/badge.svg)](https://github.com/Amir-H-SH/adobe-connect-converter/actions/workflows/release.yml)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Download and convert recorded Adobe Connect classes (**v9 – v11.2+**) into synchronized **MP4** videos or **MP3** audio files—including **PDF slides**, **PowerPoint presentations**, **anti-aliased Whiteboard annotations**, **screenshare**, and **>1-hour Pause/Resume sessions**.

<img src="docs/gui-main.png" alt="Adobe Connect Converter Desktop GUI" width="840" />

</div>

---

## Quick Download (Windows)

No Python or FFmpeg installation required—download **`AdobeConnectConverter.exe`** directly from the [**Latest Release**](https://github.com/Amir-H-SH/adobe-connect-converter/releases/latest) page (`ffmpeg.exe` is already bundled inside).

> **Windows SmartScreen Notice:** Because this open-source executable is not signed with a commercial certificate, Windows may show a *"Windows protected your PC"* prompt on first launch. Click **More info → Run anyway** (you can also verify the binary against `SHA256SUMS.txt` on the release page).

---

## How to Use (Step-by-Step)

### 1. Copy the Recording URL from Your Browser

1. Log into your university LMS / Moodle and open the recorded class in your browser.
2. Wait until the Adobe Connect player page opens, then copy the **full URL** from the browser address bar.
3. Make sure the copied link includes **`?session=...`** (this temporary token grants download access).
4. **Turn off any VPN or proxy** if your university server restricts foreign IP addresses.

<p align="center">
  <img src="docs/url-guide.png" alt="Copy full Adobe Connect URL containing session parameter" width="760" />
</p>

### 2. Add Classes to the Queue

1. Open **Adobe Connect Converter** (stay on the **Download from URL** tab).
2. Paste the link into the **URL** box.
3. Leave **Name** blank to automatically detect the class title from the recording page, or type a custom filename.
4. Press **Enter** or click **Add to Queue**. You can queue multiple classes at once.

**Queue tips:**
- **Double-click** any row (or **right-click → Rename...**) to change its output filename before starting.
- **Right-click** the queue to **Remove Selected** or **Clear Queue** (or press **Delete**).
- `Ctrl+C / V / X / A` work seamlessly on both English and Persian keyboard layouts.

### 3. Configure Output & Settings

- **Output Folder:** Defaults to `Desktop/Adobe Connect Downloads`. Click **Browse...** to change it or **Open Folder** to view saved files.
- **Format:** Choose **MP4 (Video + Audio)** or **MP3 (Audio Only)**.
- **Quality:** `720p (1280x720)` (fast, compact) or `1080p (1920x1080)` (sharper small text/diagrams).
- **Mode:**
  - `Auto (ZIP -> RTMPS)` — Tries HTTP ZIP download first; automatically switches to RTMPS streaming (port `2443`) if ZIP downloads are disabled.
  - `RTMPS Direct` — Connects straight to the media server *(recommended for Adobe Connect 11+ and classes with PDF/PPTX/Whiteboard)*.
  - `ZIP Direct` — Only attempts direct `meeting.zip` download.
- **Save original PDF/PPTX slides alongside output:** Copies the original lecture PDF/PPTX files alongside the video.
- **Delete temp ZIP after conversion:** Automatically cleans up temporary `.zip` files downloaded in ZIP mode.
- **Overwrite existing files:** Replaces existing outputs instead of skipping them.

### 4. Convert & Find Your Files

Click **Start Conversion** and watch live progress in the status bar and color-coded **Activity Log** (click **Cancel** anytime to abort cleanly).

- **Video/Audio only:** Saved directly as `Adobe Connect Downloads/<class-name>.mp4` (or `.mp3`).
- **Video + exported slides/archive:** Automatically organized inside `Adobe Connect Downloads/<class-name>/` containing both `<class-name>.mp4` and the original PDF/PPTX files.

<p align="center">
  <img src="docs/output-sample.png" alt="Sample converted output showing synchronized PDF slide and anti-aliased whiteboard annotations" width="760" />
</p>

### Converting Local `.zip` Archives or Folders

Switch to the **Local ZIP / Folder** tab, then either **drag & drop** your `.zip` archives / extracted session folders onto the queue or use **Add ZIP File(s)** / **Add Session Folder**.

---

## Troubleshooting

| Issue | Solution |
|---|---|
| **Login required / Session expired** | The `?session=...` token expires quickly. Re-open the class from your LMS and copy a fresh URL from the browser. |
| **Connection timeout / Cannot connect** | Turn off VPN/proxy (many university servers block non-local IPs) and verify the class plays normally in your browser. |
| **Windows SmartScreen warning** | Click **More info → Run anyway**, or check the file hash against `SHA256SUMS.txt`. |
| **Slides missing in ZIP mode** | Some servers exclude PDFs from `meeting.zip`. Switch **Mode** to **RTMPS Direct** and re-download. |
| **FFmpeg not found (Linux / Source)** | Install FFmpeg (`sudo apt install ffmpeg`) or place `ffmpeg.exe` next to the script. |

---

## Key Features

- **Pure-Python RTMPS / AMF0 Client (`port 2443`):** Works when direct `meeting.zip` downloads are blocked; supports AC 11.2+ edge-origin routing, automatic one-time ticket refresh on reconnect, and seamless **>1-hour stream resumption** past AMS 5 buffer caps.
- **Synchronized Slides & Whiteboard:**
  - **PDF (`pdf2swf`):** Tracks scrolled viewport midpoints (`tPgNum`/`bPgNum`/`tPgPct`/`bPgPct`) and rotations via `pypdfium2`.
  - **PowerPoint (`producer-hybrid`):** Parses Adobe Presenter `Project.js` (`projectdata` `dy*` affine layers and `cp.D` layouts) via `Pillow`.
  - **Whiteboard (`setWBSo` / `set_WB_So_*`):** Renders live strokes (`pencil`, `highlighter`, `line`, `arrow`, `rect`, `ellipse`, `text`) and erasures with **2x supersampled anti-aliasing (SSAA)**.
- **Pause/Resume Timeline Compaction:** Merges multi-part `FtContent*` pod streams using global timestamps and removes dead-air pause gaps so output duration matches the Adobe Connect web player.
- **Modern Cross-Platform GUI & Full CLI:** Fluent dark/light UI (`sv_ttk`), Windows High-DPI awareness & dark title bar sync, Linux Persian BiDi shaping (`bidi_ui.py`), Drag & Drop (`tkinterdnd2`), and a scriptable CLI.

---

## Running from Source (Linux / Windows / macOS)

### Prerequisites

- **Python 3.10+**
- **FFmpeg** in your system `PATH`
- On Ubuntu/Debian, install Tk and FFmpeg first:
  ```bash
  sudo apt update && sudo apt install -y python3-tk ffmpeg
  ```

### Installation

```bash
git clone https://github.com/Amir-H-SH/adobe-connect-converter.git
cd adobe-connect-converter
python3 -m venv .venv
source .venv/bin/activate        # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### Launch Desktop GUI

```bash
python3 main.py
```

### Command-Line Interface (CLI)

```bash
# Auto mode (auto-detects class title and saves to Desktop/Adobe Connect Downloads)
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION"

# Direct RTMPS at 1080p with custom name and output folder
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION" -m rtmps -q 1080p -o ./downloads -n lecture_01

# Audio-only MP3 export
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION" -f mp3

# Convert a local ZIP archive or downloaded work folder
python3 main.py ./meeting.zip
python3 main.py ./debug_session -n class_local

# Batch process a list of URLs/paths from a text file
python3 main.py -b urls.txt -m rtmps
```

Run `python3 main.py --help` to view all CLI flags.

---

## Architecture

```text
adobe-connect-converter/
├── main.py                        # Unified entry point (GUI when no args, CLI otherwise)
├── ac_converter/
│   ├── models.py                  # Shared dataclasses (SessionMeta, SessionTimeline, JobConfig, ...)
│   ├── url_parser.py              # URL normalization, page title & launch-page auth extraction
│   ├── downloader_zip.py          # Direct HTTP ZIP downloader with access-error diagnosis
│   ├── downloader_rtmp.py         # Pure-Python RTMPS/AMF0 client, FLV muxer, >1h resumption
│   ├── timeline.py                # Unified audio/video/slide/whiteboard timeline + Pause compaction
│   ├── asset_fetcher.py           # PDF & Adobe Presenter HTML5 slide downloader
│   ├── slide_renderer.py          # Cached PDF/PPTX + SSAA Whiteboard renderer & FFmpeg concat builder
│   ├── composer.py                # FFmpeg filter_complex builder (slides + screenshare + audio mix)
│   ├── engine.py                  # High-level ConversionEngine orchestrator with smart bundling
│   ├── cli.py                     # Command-line interface
│   ├── bidi_ui.py                 # Lightweight Persian/Arabic contextual shaper & BiDi helper (Linux Tk)
│   └── ui/app.py                  # Desktop GUI (Tkinter + sv_ttk + Drag & Drop + Win High-DPI)
├── .github/workflows/release.yml  # Automated CI tests & Windows EXE release builds
├── scripts/build_exe.py           # Standalone PyInstaller build script
└── tests/                         # Unit & local-socket integration test suite (42 tests)
```

---

## Testing & Building from Source

```bash
# Run the full test suite
python3 -W error -m unittest discover -s tests -v

# Build a standalone executable (requires: pip install -r requirements-dev.txt)
python3 scripts/build_exe.py --ffmpeg ./ffmpeg.exe
```

---

## Roadmap (Next Releases)

- **Webcam video (`cameraVoip` video + `FtStage`):** Picture-in-Picture overlay during slides/screenshare or full-frame when no share pod is active.
- **Laser pointer tracking (`setPointerSo`):** Animated pointer overlay synchronized with slide narration.
- **Whiteboard Persian text rendering:** Bundled/system TTF font + BiDi shaping for `type: "text"` annotations.
- **PDF zoom & viewport cropping:** Follow instructor zoom/pan (`zmR`, `tLOff`, `tPgPct`) instead of always fitting the full page.
- **ZIP-mode slide reconstruction:** Parse `ftcontent*.xml` from local `meeting.zip` archives.
- **Chat & File Share extraction:** Export `FtChat` transcripts (`.txt` / `.srt`) and `FtFileShare` attachments.
- **Multi-pod layout switching & post-recording edits (`indexstream`):** Support switching between multiple Share pods and server-side trimmed recordings.
- **Persistent GUI settings** (`settings.json` for theme, output path, and presets).

---

## License

MIT License — see [LICENSE](LICENSE) for details.
