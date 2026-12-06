"""
Cross-platform archive packager (macOS, Windows, Linux).

Copies the zero-dependency standalone viewer app + platform launchers
(.command for macOS, .bat for Windows, .sh for Linux) into an archive directory
and builds distributable ZIP bundles using Python's built-in zipfile module:
  1. <name>_Fast_Search_Bundle.zip (messages, SQLite FTS5, viewer — no media)
  2. Google_Photos_Ready/1_People_and_Pets_Photos.zip & 5_Videos.zip (if present)
  3. <name>_Complete_Archive.zip (store-mode lossless archive of everything)
"""

from __future__ import annotations

import os
import shutil
import stat
import zipfile
from pathlib import Path
from typing import Dict, List

PACKAGE_DIR = Path(__file__).resolve().parent
VIEWER_SERVER_SRC = PACKAGE_DIR / "viewer_server.py"
VIEWER_STATIC_SRC = PACKAGE_DIR / "static" / "sms_viewer"

LAUNCHER_MAC = """#!/bin/bash
cd "$(dirname "$0")"
echo "Starting Android Messages Backup Viewer..."
if command -v python3 >/dev/null 2>&1; then
  python3 sms_viewer_server.py --open-browser
else
  echo "Python 3 is required. Install it from https://www.python.org/downloads/ and double-click this file again."
  read -r -p "Press Enter to exit..."
fi
"""

LAUNCHER_WINDOWS = """@echo off
cd /d "%~dp0"
echo Starting Android Messages Backup Viewer...
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 sms_viewer_server.py --open-browser
  goto :end
)
where python >nul 2>nul
if %errorlevel%==0 (
  python sms_viewer_server.py --open-browser
  goto :end
)
echo Python 3 is required. Download it from https://www.python.org/downloads/ (check "Add Python to PATH") and double-click this file again.
pause
:end
"""

LAUNCHER_LINUX = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
python3 sms_viewer_server.py --open-browser
"""

PORTABLE_README = """ANDROID MESSAGES BACKUP ARCHIVE
===============================

HOW TO OPEN THE INTERACTIVE VIEWER (macOS / Windows / Linux)
------------------------------------------------------------
Simply double-click:
  - macOS:   Launch_Messages_Viewer.command
             (If macOS Gatekeeper blocks double-clicking a downloaded script,
             open Terminal in this folder and run:
               xattr -d com.apple.quarantine Launch_Messages_Viewer.command
             or run directly:
               python3 sms_viewer_server.py --open-browser)
  - Windows: Launch_Messages_Viewer.bat
  - Linux:   ./launch_messages_viewer.sh

No pip packages or internet connection required — runs 100% offline using
standard Python 3.

FALLBACK WITHOUT PYTHON
-----------------------
  - Open index.html in any web browser for static conversation transcripts
  - Open conversations_md/*.md in any text editor
  - Query messages.sqlite directly with DB Browser for SQLite or any SQL tool
"""


def install_standalone_viewer(archive_dir: str) -> List[str]:
    """Copy zero-dependency viewer server, UI assets, and OS launchers into archive_dir."""
    dst = Path(archive_dir).resolve()
    dst.mkdir(parents=True, exist_ok=True)

    created: List[str] = []

    server_dst = dst / "sms_viewer_server.py"
    shutil.copy2(VIEWER_SERVER_SRC, server_dst)
    created.append(str(server_dst))

    static_dst = dst / "sms_viewer"
    if static_dst.exists():
        shutil.rmtree(static_dst)
    shutil.copytree(VIEWER_STATIC_SRC, static_dst)
    created.append(str(static_dst))

    launchers = [
        ("Launch_Messages_Viewer.command", LAUNCHER_MAC, "\n", True),
        ("Launch_Messages_Viewer.bat", LAUNCHER_WINDOWS, "\r\n", False),
        ("launch_messages_viewer.sh", LAUNCHER_LINUX, "\n", True),
        ("README_HOW_TO_USE.txt", PORTABLE_README, "\n", False),
    ]
    for fname, content, newline, executable in launchers:
        target = dst / fname
        with open(target, "w", encoding="utf-8", newline=newline) as f:
            f.write(content)
        if executable and os.name != "nt":
            st = os.stat(target)
            os.chmod(target, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        created.append(str(target))

    return created


def _add_path_to_zip(zf: zipfile.ZipFile, base_dir: Path, rel_target: Path) -> int:
    """Recursively add a file or directory relative to base_dir to an open ZipFile."""
    full = base_dir / rel_target
    if not full.exists():
        return 0
    count = 0
    if full.is_file():
        arcname = rel_target.as_posix()
        zf.write(full, arcname)
        return 1
    for root, dirs, files in os.walk(full):
        dirs.sort()
        files.sort()
        for fn in files:
            p = Path(root) / fn
            arcname = p.relative_to(base_dir).as_posix()
            zf.write(p, arcname)
            count += 1
    return count


def package_archive(
    archive_dir: str,
    output_dir: str,
    archive_name: str = "Android_Messages_Archive",
    build_fast_search: bool = True,
    build_google_photos: bool = True,
    build_complete: bool = True,
) -> Dict[str, str]:
    """Bundle standalone viewer into archive_dir and build portable ZIP packages in output_dir."""
    src = Path(archive_dir).resolve()
    out = Path(output_dir).resolve()
    if not (src / "messages.sqlite").is_file():
        raise FileNotFoundError(
            f"Missing messages.sqlite in {src}. Run `ambm build-db` first."
        )

    out.mkdir(parents=True, exist_ok=True)
    install_standalone_viewer(str(src))

    produced: Dict[str, str] = {}

    if build_fast_search:
        fast_zip = out / f"{archive_name}_Fast_Search_Bundle.zip"
        fast_targets = [
            "Launch_Messages_Viewer.command",
            "Launch_Messages_Viewer.bat",
            "launch_messages_viewer.sh",
            "README_HOW_TO_USE.txt",
            "sms_viewer_server.py",
            "sms_viewer",
            "Backup_Verification_Report.html",
            "messages.sqlite",
            "summary.json",
            "index.html",
            "conversations",
            "conversations_md",
        ]
        with zipfile.ZipFile(fast_zip, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for item in fast_targets:
                _add_path_to_zip(zf, src, Path(item))
        produced["fast_search_bundle"] = str(fast_zip)

    if build_google_photos:
        media_dir = src / "media"
        gp_dir = out / "Google_Photos_Ready"
        for folder_name, zip_name, key in [
            ("1_People_and_Pets", "1_People_and_Pets_Photos.zip", "google_photos_people_pets"),
            ("5_Videos", "5_Videos.zip", "google_photos_videos"),
        ]:
            cat_dir = media_dir / folder_name
            if cat_dir.is_dir() and any(cat_dir.iterdir()):
                gp_dir.mkdir(parents=True, exist_ok=True)
                target_zip = gp_dir / zip_name
                with zipfile.ZipFile(target_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                    _add_path_to_zip(zf, media_dir, Path(folder_name))
                produced[key] = str(target_zip)

    if build_complete:
        complete_zip = out / f"{archive_name}_Complete_Archive.zip"
        with zipfile.ZipFile(complete_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for root, dirs, files in os.walk(src):
                dirs.sort()
                files.sort()
                for fn in files:
                    p = Path(root) / fn
                    if p.resolve() == complete_zip.resolve():
                        continue
                    arcname = p.relative_to(src).as_posix()
                    zf.write(p, arcname)
        produced["complete_archive"] = str(complete_zip)

    return produced
