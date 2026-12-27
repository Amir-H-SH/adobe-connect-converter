# Adobe Connect Downloader & Converter (v2.0)

A cross-platform Python desktop & CLI tool that downloads and converts recorded Adobe Connect classes (versions **9 through 11.2+**) into synchronized **MP4** videos or **MP3** audio files—including **PDF slides**, **Adobe Presenter PowerPoint presentations**, **anti-aliased Whiteboard annotations**, **screenshare streams**, and **multi-part Pause/Resume sessions** longer than 1 hour.

---

## Quick Download (Windows)

Download the standalone **`AdobeConnectConverter.exe`** (FFmpeg already bundled—no Python installation needed) from the [**Latest Release**](https://github.com/Amir-H-SH/adobe-connect-converter/releases/latest) page.

> **Windows SmartScreen:** Since this open-source binary is unsigned, click **More info → Run anyway** on the first launch (or check `SHA256SUMS.txt`).

---

## Key Features

- **Pure-Python RTMPS / AMF0 Client (`port 2443`)**
  - Works even when university/LMS servers disable direct `meeting.zip` downloads.
  - Handles Adobe Connect 11.2+ edge-origin routing, one-time `ticket`/`session` authentication, automatic ticket refresh on reconnect, and seamless **>1-hour stream resumption** past AMS 5 buffer caps.
  - Automatic `ZIP -> RTMPS` fallback in `auto` mode, plus offline conversion of local `.zip` archives and extracted folders.
- **Synchronized Slide & Whiteboard Reconstruction**
  - **PDF presentations (`pdf2swf`):** Downloads the original PDF, tracks scrolled viewport midpoints (`tPgNum`/`bPgNum`/`tPgPct`/`bPgPct`) and rotations, and renders crisp frames via `pypdfium2`.
  - **PowerPoint presentations (`producer-hybrid`):** Parses Adobe Presenter `Project.js` (`projectdata` `dy*` affine layers and Captivate `cp.D` layouts) and composites slide layers pixel-accurately via `Pillow`.
  - **Whiteboard drawings (`setWBSo` / `set_WB_So_*`):** Renders live instructor annotations (`pencil`, `highlighter`, `line`, `arrow`, `rect`, `ellipse`, `text`) and erasures with 2x supersampled anti-aliasing (SSAA).
  - **Smart Output Organization:** Defaults to `Desktop/Adobe Connect Downloads`. Single-file outputs are saved directly as `<name>.mp4` / `<name>.mp3`; when original PDF/PPTX slides or archives are exported alongside the video, everything is automatically bundled inside `<name>/`.
- **Pause/Resume Timeline Compaction**
  - Automatically merges multiple `FtContent*` pod streams from paused/resumed recordings using global session timestamps and removes dead-air pause gaps so output duration matches the Adobe Connect web player.
- **Desktop GUI & Full CLI**
  - Modern Fluent-themed Tkinter desktop app (`sv_ttk`) with separate **Download from URL** and **Local ZIP / Folder** tabs, dark/light toggle, Drag & Drop queue (`tkinterdnd2`), automatic class title detection from the recording page, color-coded activity log, Linux Persian BiDi shaping (`bidi_ui.py`), universal `Ctrl+C/V/X/A` across English & Persian keyboards, and instant cancellation.
  - Scriptable CLI supporting single URLs, local ZIPs, directories, and `.txt` batch files.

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
│   └── ui/app.py                  # Desktop GUI (Tkinter + sv_ttk + Drag & Drop)
├── .github/workflows/release.yml  # Automated CI tests & Windows EXE release builds
├── scripts/build_exe.py           # Standalone PyInstaller build script
└── tests/                         # Unit & local-socket integration test suite
```

---

## Requirements

- **Python 3.10+**
- **FFmpeg** installed and available in your system `PATH` (or placed next to the executable as `ffmpeg` / `ffmpeg.exe`).

Install Python dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate        # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## Usage

### 1. Desktop GUI

Launch the desktop application with no arguments:

```bash
python3 main.py
```

### 2. Command-Line Interface (CLI)

Copy the full recording URL (including `?session=...`) from your browser address bar after opening the class from your LMS:

```bash
# Auto mode (tries ZIP, falls back to RTMPS automatically; auto-detects class title)
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION"

# Direct RTMPS mode at 1080p with custom name and output folder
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

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## Building a Standalone Executable

Install dev dependencies (`pip install -r requirements-dev.txt`), then run:

```bash
# Linux / Windows standalone binary
python3 scripts/build_exe.py

# Optional: bundle ffmpeg.exe directly inside the Windows executable
python3 scripts/build_exe.py --ffmpeg ./ffmpeg.exe
```

The built binary will appear in `dist/AdobeConnectConverter` (or `dist/AdobeConnectConverter.exe` on Windows).

---

## Roadmap (Next Releases)

- **Webcam video (`cameraVoip` video + `FtStage`):** Picture-in-Picture overlay during slides/screenshare or full-frame when no share pod is active.
- **Laser pointer tracking (`setPointerSo`):** Animated pointer overlay synchronized with slide narration.
- **Whiteboard Persian text rendering:** System/bundled TTF font + BiDi shaping for `type: "text"` annotations.
- **PDF zoom & viewport cropping:** Follow instructor zoom/pan (`zmR`, `tLOff`, `tPgPct`) instead of always fitting the full page.
- **ZIP-mode slide reconstruction:** Parse `ftcontent*.xml` from local `meeting.zip` archives.
- **Chat & File Share extraction:** Export `FtChat` transcripts (`.txt` / `.srt`) and `FtFileShare` attachments.
- **Multi-pod layout switching & post-recording edits (`indexstream`):** Support switching between multiple Share pods and server-side trimmed recordings.
- **Persistent GUI settings** (`settings.json` for theme, output path, and presets).

---

## License

MIT License — see [LICENSE](LICENSE) for details.
