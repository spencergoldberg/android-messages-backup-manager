"""Tests for streaming SMS/MMS/RCS extraction and upstream submodule bridge using synthetic data."""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import pytest

from android_messages_backup_manager import upstream_bridge
from android_messages_backup_manager.extractor import (
    extract_conversations_and_media,
    normalize_single_address,
    normalize_thread_key,
    sanitize_filename_component,
    sniff_extension,
)
from android_messages_backup_manager.sample_data import (
    AMR_BYTES,
    FALLBACK_JPG,
    FALLBACK_PNG,
    MP4_BYTES,
    PDF_BYTES,
    QCELP_BYTES,
    generate_sample_xml,
)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_phone_and_thread_normalization():
    assert normalize_single_address("(555) 010-1001") == "+15550101001"
    assert normalize_single_address("1-555-010-1001") == "+15550101001"
    assert normalize_single_address("+15550101001") == "+15550101001"
    assert normalize_single_address("22395") == "22395"
    assert normalize_single_address("SampleApp") == "SampleApp"
    assert normalize_single_address("group@rcs.google.com") == "group@rcs.google.com"

    k1, _, g1 = normalize_thread_key("+15550102002~+15550101001")
    k2, _, g2 = normalize_thread_key("555-010-1001~15550102002")
    assert g1 and g2
    assert k1 == k2


def test_sanitize_and_sniff():
    assert sanitize_filename_component("sub/dir/photo?v=1") == "photo"
    assert sanitize_filename_component("CON.txt") == "_CON.txt"
    assert sniff_extension(FALLBACK_JPG, "image", "*") == "jpg"
    assert sniff_extension(FALLBACK_PNG, "image", "*") == "png"
    assert sniff_extension(PDF_BYTES, "application", "pdf") == "pdf"
    assert sniff_extension(MP4_BYTES, "video", "*") == "mp4"
    assert sniff_extension(AMR_BYTES, "audio", "*") == "amr"


def test_upstream_submodule_bridge_available():
    repo = upstream_bridge.find_upstream_repo()
    assert repo is not None, "Expected vendor/SMS-backup-and-restore-extractor submodule to be initialized"
    if sys.version_info >= (3, 12):
        mod = upstream_bridge.load_upstream_module("mms_media_extractor")
        assert mod is not None
        assert hasattr(mod, "reconstruct_mms_media")


def test_full_extraction_on_synthetic_sample(tmp_path: Path):
    xml_path = tmp_path / "sms-sample-backup.xml"
    out_dir = tmp_path / "extracted"
    generate_sample_xml(str(xml_path))

    stats = extract_conversations_and_media(
        input_path=str(xml_path),
        output_dir=str(out_dir),
        output_format="both",
    )

    # 5 SMS tags in sample (1 is exact duplicate -> skipped in DB), 5 MMS tags
    assert stats.sms_count == 5
    assert stats.mms_count == 5
    assert stats.duplicate_messages_skipped == 1
    # 4 conversations: Alice 1-on-1, Bob 1-on-1, Alice+Bob MMS Group, RCS Group
    assert stats.conversations_count == 4
    # 10 media references total, 1 duplicate JPEG deduplicated -> 9 unique saved
    assert stats.media_references == 10
    assert stats.media_unique_saved == 9
    assert stats.media_duplicates_reused == 1
    assert stats.media_errors == 0

    media_files = os.listdir(out_dir / "media")
    assert len(media_files) == 9
    exts = {os.path.splitext(f)[1].lower() for f in media_files}
    assert exts == {".jpg", ".png", ".gif", ".pdf", ".mp4", ".amr", ".qcp"}

    assert (out_dir / "index.html").is_file()
    assert (out_dir / "summary.json").is_file()
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["conversations_count"] == 4

    html_files = sorted(os.listdir(out_dir / "conversations"))
    md_files = sorted(os.listdir(out_dir / "conversations_md"))
    assert len(html_files) == 4
    assert len(md_files) == 4

    alice_html = [f for f in html_files if "Alice_Johnson" in f and not f.startswith(("Group_", "RCS_Group_"))][0]
    content = (out_dir / "conversations" / alice_html).read_text(encoding="utf-8")
    assert "Ready for the weekend trail hike?" in content
    assert "trail_map.pdf" in content

    rcs_html = [f for f in html_files if f.startswith("RCS_Group_")][0]
    rcs_content = (out_dir / "conversations" / rcs_html).read_text(encoding="utf-8")
    assert "Welcome to the RCS hiking group chat!" in rcs_content
    assert "Alice Johnson (+15550101001)" in rcs_content


def test_rcs_and_qcelp_minimal(tmp_path: Path):
    xml = f"""<?xml version='1.0' encoding='UTF-8'?>
<smses count="3">
  <sms address="+15550103001" date="1700000000000" type="1" body="Hi" contact_name="Jordan" />
  <sms address="+15550103002" date="1700000001000" type="1" body="Yo" contact_name="Casey" />
  <mms date="1700000002000" msg_box="1" address="thread999@rcs.google.com" contact_name="(Unknown)">
    <parts>
      <part seq="0" ct="text/plain" text="RCS audio clip" />
      <part seq="1" ct="audio/vnd.qcelp" cl="note.qcp" data="{_b64(QCELP_BYTES)}" />
    </parts>
    <addrs>
      <addr address="+15550103001" type="137" />
      <addr address="+15550103002" type="151" />
    </addrs>
  </mms>
</smses>
"""
    p = tmp_path / "sms-rcs.xml"
    p.write_text(xml, encoding="utf-8")
    out = tmp_path / "out"
    stats = extract_conversations_and_media(str(p), str(out), output_format="both")
    assert stats.media_unique_saved == 1
    assert stats.media_by_category["audio"] == 1
    rcs_files = [f for f in os.listdir(out / "conversations") if f.startswith("RCS_Group_Jordan_")]
    assert len(rcs_files) == 1


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="Upstream SMS-backup-and-restore-extractor uses Python 3.12+ f-string syntax",
)
def test_upstream_media_only_cli_delegation(tmp_path: Path):
    from android_messages_backup_manager.cli import main as cli_main

    in_dir = tmp_path / "in"
    in_dir.mkdir()
    xml_path = in_dir / "sms-sample.xml"
    generate_sample_xml(str(xml_path))
    out_dir = tmp_path / "media_only_out"

    rc = cli_main(["extract", "-i", str(xml_path), "-o", str(out_dir), "--media-only"])
    assert rc == 0
    extracted_files = os.listdir(out_dir)
    assert len(extracted_files) >= 5

