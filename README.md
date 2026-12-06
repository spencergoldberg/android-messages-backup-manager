# Android Messages Backup Manager

Cross-platform (**macOS**, **Windows**, and **Linux**) command-line and visual archive manager for Android **SMS**, **MMS**, and **RCS** message backups created with [SMS Backup & Restore](https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore&hl=en_US&pli=1).

Built to handle multi-gigabyte XML backups in constant memory, deduplicate media, preserve and repair EXIF timestamps & GPS metadata, organize photos for Google Photos, index everything in SQLite FTS5, and browse your message history in an offline Material You web viewer (Phone frame & Wide Desktop modes).

> **100% Offline & Private:** All parsing, indexing, optional AI photo tagging, and browsing run entirely on your local machine. No data is ever transmitted to external servers.

---

## Features

- **Constant-Memory Streaming Extraction (`ambm extract`)**: Parses huge (7+ GB) XML backups in a single pass with `lxml.etree.iterparse`, merges SMS + MMS + group MMS (`~`-delimited) + Google Messages RCS groups (`@rcs.google.com`), deduplicates identical messages and MD5-identical media attachments, and generates static HTML + Markdown transcripts.
- **SQLite FTS5 Search Database (`ambm build-db`)**: Indexes all conversations, messages, and attachments into a portable `messages.sqlite` database with full-text search.
- **EXIF Preservation, Lossless Stamping & Smart Media Organization (`ambm organize`)**:
  - Preserves original camera EXIF capture dates and GPS coordinates untouched (no pixel re-encoding).
  - Losslessly populates missing EXIF timestamps on carrier-stripped MMS photos/videos from message timestamps so photo libraries (e.g., Google Photos) sort them on the right date.
  - Generates browser-compatible JPEG previews for `.heic`/`.heif` photos.
  - Sorts media into clean, Google Photos-ready folders:
    - `1_People_and_Pets/` *(with optional local YOLOv8n detection)*
    - `2_Other_Photos/`
    - `3_Screenshots_and_Documents/`
    - `4_GIFs_Stickers_and_Memes/`
    - `5_Videos/`
    - `6_Audio/`
    - `7_PDFs/`
- **Interactive Material You Viewer (`ambm view`)**: Zero-dependency Python 3 web app featuring:
  - Toggleable **Phone View** and **Wide Desktop** layouts, plus **Light / Dark Mode**
  - Instant full-text search across messages, subjects, filenames, and detected photo tags
  - Month jump, date range filtering, and jump-to-context from search results or media lightbox
  - Fullscreen lightbox with EXIF date, camera model, GPS map link, HTTP `206` Range video/audio streaming, and original file download
  - Works in both **Complete Archive** mode (with media) and **Fast Search Bundle** mode (lightweight text + SQLite index)
- **Archive Integrity Verifier (`ambm verify`)**: Checks database counts, media completeness, and zero broken HTML links, with optional `Backup_Verification_Report.html`.
- **Cross-Platform Portable Packager (`ambm package`)**: Bundles a zero-dependency standalone viewer + double-click launchers for macOS (`.command`), Windows (`.bat`), and Linux (`.sh`), plus optional `Fast_Search_Bundle.zip`, `Google_Photos_Ready/*.zip`, and lossless store-mode `Complete_Archive.zip`.
- **Synthetic Test Data Generator (`ambm generate-sample`)**: Creates a 100% fake SMS/MMS/RCS XML backup so you can safely test the entire pipeline before running it on your personal archive.

---

## Dependencies & Upstream Projects

This software depends on and builds directly upon two foundational projects:

1. **[SMS Backup & Restore (Android App)](https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore&hl=en_US&pli=1)** by SyncTech Pty Ltd
   - Prerequisite Android application used to export your phone's SMS, MMS, and RCS history into an XML backup file (`sms-*.xml`).
2. **[SMS-backup-and-restore-extractor](https://github.com/raleighlittles/SMS-backup-and-restore-extractor)** by Raleigh Littles
   - Included as a Git submodule at [`vendor/SMS-backup-and-restore-extractor`](vendor/SMS-backup-and-restore-extractor).
   - Provides the original MMS media extraction conventions and powers the legacy `--media-only` (`-t sms`), call-log (`-t calls`), and vCard (`-t vcf`) extraction modes.

---

## Step 0: Create a Backup on Android

1. Install **[SMS Backup & Restore](https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore&hl=en_US&pli=1)** from the Google Play Store on your Android phone.
2. Open the app, tap **Set up a backup**, enable **Messages** (including **MMS** / attachments & emojis under Advanced Options), and choose a backup destination (local phone storage, Google Drive, etc.).
3. Run the backup to produce an XML file such as `sms-YYYYMMDDHHMMSS.xml`.
4. Copy the XML file onto your Mac or Windows computer.

---

## Installation

### Prerequisites

- **Python 3.10 or newer**
  - **macOS**: `brew install python` or download from [python.org](https://www.python.org/downloads/)
  - **Windows**: Download from [python.org](https://www.python.org/downloads/) (check **"Add Python to PATH"**)
- **Git** (to clone with the upstream submodule)
- *(Optional)* **ExifTool** — recommended for stamping EXIF/CreateDate onto non-JPEG formats (`.heic`, `.png`, `.webp`, `.mp4`, `.3gp`). JPEGs are stamped losslessly via pure Python (`piexif`) even without ExifTool.
  - **macOS**: `brew install exiftool`
  - **Windows**: `winget install OliverBetz.ExifTool`

### Clone the Repository (with Upstream Submodule)

```bash
git clone --recurse-submodules https://github.com/spencergoldberg/android-messages-backup-manager.git
cd android-messages-backup-manager
```

*(If you already cloned without `--recurse-submodules`, run `git submodule update --init --recursive`.)*

### Option A: One-Command Installer (Recommended)

**macOS / Linux:**

```bash
./scripts/install_mac.sh          # Core + EXIF/HEIC media support (recommended)
# Or include local YOLOv8n AI People & Pets tagging:
./scripts/install_mac.sh --ai

source .venv/bin/activate
```

**Windows (PowerShell):**

```powershell
.\scripts\install_windows.ps1              # Core + EXIF/HEIC media support (recommended)
# Or include local YOLOv8n AI People & Pets tagging:
.\scripts\install_windows.ps1 -Profile ai

.\.venv\Scripts\Activate.ps1
```

*(Windows users can also double-click `scripts\install_windows.bat`.)*

### Option B: Manual `pip` Install

```bash
python3 -m venv .venv
source .venv/bin/activate         # Windows PowerShell: .\.venv\Scripts\Activate.ps1

# Choose one installation profile:
pip install -e .                  # Core only (extraction, SQLite FTS5, viewer, packager)
pip install -e ".[media]"         # + Pillow, pillow-heif (HEIC previews), piexif (JPEG EXIF)
pip install -e ".[ai]"            # + YOLOv8n + ONNX Runtime for People & Pets photo tagging
```

---

## Quick Start (Test with Fake Synthetic Data First!)

Before pointing the tool at your real backup, verify your installation end-to-end with 100% synthetic fake data:

```bash
# 1. Generate a fake SMS/MMS/RCS XML backup (fake contacts & sample attachments)
ambm generate-sample -o /tmp/sample-sms.xml

# 2. Run the full pipeline and open the interactive web viewer in your browser
ambm pipeline -i /tmp/sample-sms.xml -o /tmp/sample-output --skip-ai --view --overwrite
```

On Windows PowerShell:

```powershell
ambm generate-sample -o "$env:TEMP\sample-sms.xml"
ambm pipeline -i "$env:TEMP\sample-sms.xml" -o "$env:TEMP\sample-output" --skip-ai --view --overwrite
```

---

## Running on Your Real Backup

### Full Pipeline (One Command)

```bash
ambm pipeline \
  -i /path/to/sms-backup.xml \
  -o /path/to/my-messages-archive \
  --timezone America/Los_Angeles \
  --package \
  --view
```

Pass `--skip-ai` if you don't want YOLOv8n People & Pets classification (or didn't install `.[ai]`). Omit `--timezone` to automatically use your computer's local timezone.

### Step-by-Step Commands

| Command | Purpose |
| --- | --- |
| `ambm extract -i <xml_or_dir> -o <extracted_dir>` | Stream XML into per-conversation HTML/MD + deduplicated `media/` |
| `ambm extract -i <xml_or_dir> -o <out> --media-only` | Delegate directly to upstream `SMS-backup-and-restore-extractor` |
| `ambm extract -i <calls_dir> -o <out> -t calls` | Generate call log via upstream `call_log_generator.py` |
| `ambm extract -i <contacts.vcf> -o <out> -t vcf` | Extract vCard media via upstream `contacts_vcard_extractor.py` |
| `ambm build-db -d <extracted_dir>` | Build `messages.sqlite` with FTS5 full-text search index |
| `ambm organize -i <extracted_dir> -o <archive_dir>` | Categorize media, preserve/stamp EXIF dates, generate HEIC previews, enrich DB |
| `ambm verify -d <archive_dir> --html` | Verify zero broken links & write `Backup_Verification_Report.html` |
| `ambm package -d <archive_dir> -o <zips_dir>` | Bundle standalone viewer + Mac/Windows launchers + portable ZIPs |
| `ambm view -d <archive_dir> --open-browser` | Launch local Material You web viewer |
| `ambm generate-sample -o <path.xml>` | Generate synthetic test XML backup |

You can also invoke the CLI via `android-messages-backup-manager` or `python -m android_messages_backup_manager`.

---

## Opening a Packaged Portable Archive (No `pip` Required)

When you run `ambm package` (or `ambm pipeline --package`), the output archive includes a **zero-dependency** standalone viewer (`sms_viewer_server.py` + `sms_viewer/`) and double-click launchers:

- **macOS**: Double-click `Launch_Messages_Viewer.command`
  - *Note on macOS Gatekeeper*: If macOS blocks a downloaded `.command` file, either allow it in **System Settings → Privacy & Security → Open Anyway**, clear the quarantine flag once (`xattr -d com.apple.quarantine Launch_Messages_Viewer.command`), or run `python3 sms_viewer_server.py --open-browser` in Terminal.
- **Windows**: Double-click `Launch_Messages_Viewer.bat`
- **Linux**: Run `./launch_messages_viewer.sh`

---

## Running Automated Tests

All tests use 100% synthetic test fixtures (no personal data):

```bash
pip install -e ".[media,dev]"
pytest -v
```

GitHub Actions automatically runs the full test suite on **macOS**, **Windows**, and **Ubuntu** across Python 3.10, 3.11, and 3.12.

---

## License & Attribution

Licensed under the **Apache License, Version 2.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE).

- Builds on [SMS-backup-and-restore-extractor](https://github.com/raleighlittles/SMS-backup-and-restore-extractor) by Raleigh Littles (included via Git submodule).
- Processes XML backups created by [SMS Backup & Restore](https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore&hl=en_US&pli=1) by SyncTech Pty Ltd.
