# Adobe Connect Downloader & Converter (v2.0)

A cross-platform Python desktop & CLI tool that downloads and converts recorded Adobe Connect classes (versions **9 through 11.2+**) into synchronized **MP4** videos or **MP3** audio files—including **PDF slides**, **Adobe Presenter PowerPoint presentations**, **live Whiteboard annotations**, **screenshare streams**, and **multi-part Pause/Resume sessions** longer than 1 hour.

---

## Key Features

- **Pure-Python RTMPS / AMF0 Client (`port 2443`)**
  - Works even when university/LMS servers disable direct `meeting.zip` downloads.
  - Handles Adobe Connect 11.2+ edge-origin routing, one-time `ticket`/`session` authentication, automatic ticket refresh on reconnect, and seamless **>1-hour stream resumption** past AMS 5 buffer caps.
  - Automatic `ZIP -> RTMPS` fallback in `auto` mode, plus offline conversion of local `.zip` archives and extracted folders.
- **Synchronized Slide & Whiteboard Reconstruction**
  - **PDF presentations (`pdf2swf`):** Downloads the original PDF, tracks scrolled viewport midpoints (`tPgNum`/`bPgNum`/`tPgPct`/`bPgPct`) and rotations, and renders crisp frames via `pypdfium2`.
  - **PowerPoint presentations (`producer-hybrid`):** Parses Adobe Presenter `Project.js` (`projectdata` `dy*` affine layers and Captivate `cp.D` layouts) and composites slide layers pixel-accurately via `Pillow`.
  - **Whiteboard drawings (`setWBSo` / `set_WB_So_*`):** Renders live instructor annotations (`pencil`, `highlighter`, `line`, `arrow`, `rect`, `ellipse`, `text`) and erasures synchronized with audio.
  - **Original Asset Export:** Optionally saves the original lecture PDF/PPTX files into `<output_name>_assets/`.
- **Pause/Resume Timeline Compaction**
  - Automatically merges multiple `FtContent*` pod streams from paused/resumed recordings using global session timestamps and removes dead-air pause gaps so output duration matches the Adobe Connect web player.
- **Desktop GUI & Full CLI**
  - Modern Fluent-themed Tkinter desktop app (`sv_ttk`) with dark/light toggle, Drag & Drop queue (`tkinterdnd2`), universal `Ctrl+C/V/X/A` support across English & Persian keyboard layouts, and instant cancellation.
  - Scriptable CLI supporting single URLs, local ZIPs, directories, and `.txt` batch files.

---

## Architecture

```text
adobe-connect-converter/
├── main.py                        # Unified entry point (GUI when no args, CLI otherwise)
├── ac_converter/
│   ├── models.py                  # Shared dataclasses (SessionMeta, SessionTimeline, JobConfig, ...)
│   ├── url_parser.py              # URL normalization & launch-page metadata/auth extraction
│   ├── downloader_zip.py          # Direct HTTP ZIP downloader with access-error diagnosis
│   ├── downloader_rtmp.py         # Pure-Python RTMPS/AMF0 client, FLV muxer, >1h resumption
│   ├── timeline.py                # Unified audio/video/slide/whiteboard timeline + Pause compaction
│   ├── asset_fetcher.py           # PDF & Adobe Presenter HTML5 slide downloader
│   ├── slide_renderer.py          # Cached PDF/PPTX + Whiteboard frame renderer & FFmpeg concat builder
│   ├── composer.py                # FFmpeg filter_complex builder (slides + screenshare + audio mix)
│   ├── engine.py                  # High-level ConversionEngine orchestrator with cancellation
│   ├── cli.py                     # Command-line interface
│   └── ui/app.py                  # Desktop GUI (Tkinter + sv_ttk + Drag & Drop)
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

Download and render a recorded class directly from its browser URL (copy the full URL including `?session=...` after opening the recording from your LMS):

```bash
# Auto mode (tries ZIP, falls back to RTMPS automatically)
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION" -o ./downloads -n lecture_01

# Direct RTMPS mode at 1080p
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION" -m rtmps -q 1080p -n lecture_01

# Audio-only MP3 export
python3 main.py "https://online.example.edu/p123456/?page=m&session=YOUR_SESSION" -f mp3 -n lecture_01_audio

# Convert a local ZIP archive or downloaded work folder
python3 main.py ./meeting.zip -o ./downloads
python3 main.py ./debug_session -o ./downloads -n class_local

# Batch process a list of URLs/paths from a text file
python3 main.py -b urls.txt -o ./downloads -m rtmps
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

## License

MIT License — see [LICENSE](LICENSE) for details.
