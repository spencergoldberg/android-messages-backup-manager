"""Tests for SQLite FTS5 database builder, EXIF organizer, and integrity verifier."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import piexif

from android_messages_backup_manager.db_builder import build_database
from android_messages_backup_manager.extractor import extract_conversations_and_media
from android_messages_backup_manager.organizer import (
    CAT_AUDIO,
    CAT_GIFS_STICKERS,
    CAT_OTHER_PHOTOS,
    CAT_PDFS,
    CAT_SCREENSHOTS,
    CAT_VIDEOS,
    organize_and_tag_archive,
)
from android_messages_backup_manager.sample_data import generate_sample_xml
from android_messages_backup_manager.verifier import verify_archive


def test_build_db_organize_exif_and_verify(tmp_path: Path):
    xml_path = tmp_path / "sms-sample.xml"
    extracted_dir = tmp_path / "extracted"
    archive_dir = tmp_path / "archive"
    cache_dir = tmp_path / "cache"

    generate_sample_xml(str(xml_path))
    extract_conversations_and_media(str(xml_path), str(extracted_dir), output_format="both")

    db_stats = build_database(str(extracted_dir))
    assert db_stats["conversations"] == 4
    # 10 raw messages minus 1 exact duplicate SMS = 9 unique messages
    assert db_stats["messages"] == 9
    assert db_stats["attachments"] == 10
    assert (extracted_dir / "messages.sqlite").is_file()

    # Verify FTS5 full-text search works before organization
    conn = sqlite3.connect(str(extracted_dir / "messages.sqlite"))
    hits = conn.execute(
        "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '\"cortado\"'"
    ).fetchone()[0]
    conn.close()
    assert hits == 1

    # Run organization + lossless EXIF preservation/stamping (skipping YOLO so test stays fast & deterministic)
    summary = organize_and_tag_archive(
        extracted_dir=str(extracted_dir),
        output_dir=str(archive_dir),
        timezone_name="America/Los_Angeles",
        cache_dir=str(cache_dir),
        skip_ai=True,
        overwrite=True,
    )

    cats = summary["categorized_media_counts"]
    assert cats[CAT_OTHER_PHOTOS] == 2       # trailhead_camera.jpg + sunset_no_exif.jpg
    assert cats[CAT_SCREENSHOTS] == 1        # Screenshot_20240615_weather.png
    assert cats[CAT_GIFS_STICKERS] == 2      # tenor_celebrate.gif + cutout_sticker.png (transparent)
    assert cats[CAT_VIDEOS] == 1             # campfire_clip.mp4
    assert cats[CAT_AUDIO] == 2              # voice_memo.amr + legacy_audio.qcp
    assert cats[CAT_PDFS] == 1               # trail_map.pdf

    # Verify EXIF preservation on camera photo AND lossless EXIF stamping on carrier-stripped JPEG!
    other_dir = archive_dir / "media" / CAT_OTHER_PHOTOS
    jpgs = sorted(other_dir.glob("*.jpg"))
    assert len(jpgs) == 2

    orig_cam_jpg = [p for p in jpgs if "trailhead_camera" in p.name][0]
    stripped_jpg = [p for p in jpgs if "sunset_no_exif" in p.name][0]

    orig_exif = piexif.load(str(orig_cam_jpg))
    assert orig_exif["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2024:06:15 10:30:00"
    assert piexif.GPSIFD.GPSLatitude in orig_exif["GPS"]
    assert orig_exif["0th"][piexif.ImageIFD.Model] == b"Galaxy Test S99"

    stamped_exif = piexif.load(str(stripped_jpg))
    # Message timestamp 1718473200000 ms == 2024-06-15 17:40:00 UTC == 2024-06-15 10:40:00 PDT (-07:00)
    assert stamped_exif["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2024:06:15 10:40:00"
    assert stamped_exif["Exif"][0x9011] == b"-07:00"

    # Verify enriched SQLite metadata
    conn = sqlite3.connect(str(archive_dir / "messages.sqlite"))
    conn.row_factory = sqlite3.Row
    gps_rows = conn.execute("SELECT * FROM attachments WHERE has_gps = 1").fetchall()
    assert len(gps_rows) >= 1
    assert abs(gps_rows[0]["gps_lat"] - 37.775) < 0.01
    assert abs(gps_rows[0]["gps_lon"] - (-122.4194)) < 0.01
    assert gps_rows[0]["camera_model"] == "SampleCam Galaxy Test S99"

    # Verify FTS5 searches category/detected label terms (e.g. 'screenshot', 'sticker')
    sticker_hits = conn.execute(
        "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '\"sticker\"'"
    ).fetchone()[0]
    assert sticker_hits == 1
    conn.close()

    # Verify archive integrity & zero broken links after path rewriting
    report = verify_archive(str(archive_dir), write_html_report=True)
    assert report["ok"] is True
    assert report["broken_html_links"] == []
    assert report["missing_media_files"] == []
    assert report["html_links_checked"] > 0
    assert (archive_dir / "Backup_Verification_Report.html").is_file()
