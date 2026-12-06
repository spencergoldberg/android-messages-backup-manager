"""Tests for the Material You viewer HTTP server, cross-platform packager, and CLI pipeline."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

from android_messages_backup_manager.cli import main as cli_main
from android_messages_backup_manager.viewer_server import make_handler


def _http_get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def test_cli_pipeline_viewer_and_portable_package(tmp_path: Path):
    sample_xml = tmp_path / "sms-sample.xml"
    out_root = tmp_path / "run_out"

    # 1. Run CLI generate-sample and pipeline --package
    assert cli_main(["generate-sample", "-o", str(sample_xml)]) == 0
    assert sample_xml.is_file()

    rc = cli_main(
        [
            "pipeline",
            "-i",
            str(sample_xml),
            "-o",
            str(out_root),
            "--skip-ai",
            "--package",
            "--timezone",
            "America/Los_Angeles",
            "--name",
            "Test_Archive",
            "--overwrite",
        ]
    )
    assert rc == 0

    archive_dir = out_root / "archive"
    zips_dir = out_root / "zips"
    fast_zip = zips_dir / "Test_Archive_Fast_Search_Bundle.zip"
    complete_zip = zips_dir / "Test_Archive_Complete_Archive.zip"
    videos_zip = zips_dir / "Google_Photos_Ready" / "5_Videos.zip"

    assert fast_zip.is_file()
    assert complete_zip.is_file()
    assert videos_zip.is_file()

    # Check required portable launchers exist inside Fast Search Bundle
    with zipfile.ZipFile(fast_zip) as zf:
        names = set(zf.namelist())
        assert "sms_viewer_server.py" in names
        assert "sms_viewer/index.html" in names
        assert "sms_viewer/app.js" in names
        assert "sms_viewer/styles.css" in names
        assert "Launch_Messages_Viewer.command" in names
        assert "Launch_Messages_Viewer.bat" in names
        assert "launch_messages_viewer.sh" in names
        assert "messages.sqlite" in names
        assert "Backup_Verification_Report.html" in names
        # Fast Search Bundle must NOT include media binaries
        assert not any(n.startswith("media/") for n in names)

    # 2. Start live viewer HTTP server on ephemeral port against complete archive
    handler_cls = make_handler(
        archive_dir=str(archive_dir),
        db_path=str(archive_dir / "messages.sqlite"),
        timezone_name="America/Los_Angeles",
        title="Test Messages Archive",
        owner_name="Tester",
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # Static HTML & JS
        with urllib.request.urlopen(f"{base_url}/", timeout=5) as r:
            body = r.read().decode("utf-8")
            assert r.status == 200
            assert "Android Messages Archive" in body

        with urllib.request.urlopen(f"{base_url}/static/app.js", timeout=5) as r:
            assert r.status == 200

        # Verification report endpoint
        with urllib.request.urlopen(f"{base_url}/Backup_Verification_Report.html", timeout=5) as r:
            assert r.status == 200
            assert "VERIFIED" in r.read().decode("utf-8")

        # Path traversal protection
        try:
            urllib.request.urlopen(f"{base_url}/static/../viewer_server.py", timeout=5)
            assert False, "Expected HTTP 403/404 for path traversal"
        except urllib.error.HTTPError as e:
            assert e.code in (403, 404)

        # /api/overview
        ov = _http_get_json(f"{base_url}/api/overview")
        assert ov["title"] == "Test Messages Archive"
        assert ov["owner_name"] == "Tester"
        assert ov["has_media_files"] is True
        assert ov["has_categories"] is True
        assert ov["has_verifier_report"] is True
        assert ov["totals"]["total_messages"] == 9
        assert len(ov["conversations"]) == 4

        conv_id = ov["conversations"][0]["id"]
        tl = _http_get_json(f"{base_url}/api/conversations/{conv_id}/timeline")
        assert len(tl["months"]) >= 1

        msgs = _http_get_json(f"{base_url}/api/conversations/{conv_id}/messages?page=1&limit=20")
        assert msgs["mode"] == "paged"
        assert len(msgs["messages"]) >= 1

        # around_id context endpoint
        target_msg_id = msgs["messages"][0]["id"]
        around = _http_get_json(f"{base_url}/api/conversations/{conv_id}/messages?around_id={target_msg_id}")
        assert around["mode"] == "around"
        assert around["highlight_id"] == target_msg_id

        # /api/search
        search = _http_get_json(f"{base_url}/api/search?q=cortado")
        assert search["total"] == 1
        assert "cortado" in search["results"][0]["body"].lower()

        # /api/media + HTTP 206 Range request + ?download=1
        media_resp = _http_get_json(f"{base_url}/api/media?page=1&limit=20")
        assert media_resp["total"] == 10
        sample_fn = media_resp["items"][0]["filename"]

        req_range = urllib.request.Request(
            f"{base_url}/media/{sample_fn}",
            headers={"Range": "bytes=0-15"},
        )
        with urllib.request.urlopen(req_range, timeout=5) as r:
            assert r.status == 206
            assert len(r.read()) <= 16
            assert "Content-Range" in r.headers

        with urllib.request.urlopen(f"{base_url}/media/{sample_fn}?download=1", timeout=5) as r:
            assert r.status == 200
            assert "attachment;" in r.headers.get("Content-Disposition", "")

        # /api/coverage
        cov = _http_get_json(f"{base_url}/api/coverage")
        assert len(cov["by_year"]) >= 1
        assert len(cov["per_conversation_years"]) >= 4
    finally:
        server.shutdown()
        server.server_close()

    # 3. Verify the standalone zero-dependency sms_viewer_server.py extracted from Fast_Search_Bundle.zip runs cleanly!
    unzipped_fast = tmp_path / "unzipped_fast"
    with zipfile.ZipFile(fast_zip) as zf:
        zf.extractall(unzipped_fast)

    # Confirm standalone script compiles and parses CLI help with zero external package imports
    res = subprocess.run(
        [sys.executable, str(unzipped_fast / "sms_viewer_server.py"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Android Messages Backup Archive Viewer" in res.stdout
