"""
Archive integrity verifier for extracted and organized SMS/MMS backup archives.
Checks SQLite database statistics, disk media completeness, and static HTML links,
and optionally generates a self-contained Backup_Verification_Report.html.
"""

from __future__ import annotations

import html
import os
import re
import sqlite3
from typing import Dict, List, Set
from urllib.parse import unquote


def verify_archive(archive_dir: str, write_html_report: bool = False) -> dict:
    """Verify database integrity, media presence, and static HTML links in archive_dir."""
    archive_dir = os.path.abspath(archive_dir)
    db_path = os.path.join(archive_dir, "messages.sqlite")
    media_dir = os.path.join(archive_dir, "media")
    conv_dir = os.path.join(archive_dir, "conversations")

    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"Missing messages.sqlite in {archive_dir}")

    # 1. Scan media files on disk
    disk_files: Dict[str, str] = {}
    if os.path.isdir(media_dir):
        for root, _, files in os.walk(media_dir):
            for fn in files:
                rel = os.path.relpath(os.path.join(root, fn), archive_dir).replace("\\", "/")
                disk_files[fn] = rel

    # 2. Query SQLite database
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conv_count = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        msg_stats = dict(
            conn.execute(
                """
                SELECT
                    COUNT(*) AS total_messages,
                    SUM(CASE WHEN kind = 'sms' THEN 1 ELSE 0 END) AS sms_count,
                    SUM(CASE WHEN kind = 'mms' THEN 1 ELSE 0 END) AS mms_count,
                    MIN(NULLIF(date_only, '0000-00-00')) AS min_date,
                    MAX(NULLIF(date_only, '0000-00-00')) AS max_date
                FROM messages
                """
            ).fetchone()
        )
        att_rows = conn.execute("SELECT DISTINCT filename FROM attachments").fetchall()
        db_filenames: Set[str] = {r["filename"] for r in att_rows}
        att_links_count = conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0]

        att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attachments)").fetchall()}
        category_counts: Dict[str, int] = {}
        exif_summary: Dict[str, int] = {}
        if "category" in att_cols:
            category_counts = {
                r["category"]: r["cnt"]
                for r in conn.execute(
                    "SELECT category, COUNT(DISTINCT filename) AS cnt FROM attachments WHERE category != '' GROUP BY category ORDER BY category"
                ).fetchall()
            }
            exif_row = conn.execute(
                """
                SELECT
                    COUNT(DISTINCT CASE WHEN has_original_exif = 1 THEN filename END) AS original_exif_files,
                    COUNT(DISTINCT CASE WHEN has_gps = 1 THEN filename END) AS gps_files,
                    COUNT(DISTINCT CASE WHEN exif_date != '' THEN filename END) AS dated_files
                FROM attachments
                """
            ).fetchone()
            exif_summary = dict(exif_row)
    finally:
        conn.close()

    missing_media_files = sorted(fn for fn in db_filenames if fn not in disk_files) if disk_files else []

    # 3. Verify static HTML media links
    checked_links = 0
    broken_links: List[str] = []
    if os.path.isdir(conv_dir) and disk_files:
        for fn in sorted(os.listdir(conv_dir)):
            if not fn.endswith(".html"):
                continue
            html_path = os.path.join(conv_dir, fn)
            with open(html_path, "r", encoding="utf-8") as f:
                text = f.read()
            for match in re.finditer(r'(?:href|src)="(\.\./media/[^"]+)"', text):
                rel_link = unquote(match.group(1))
                checked_links += 1
                target = os.path.normpath(os.path.join(conv_dir, *rel_link.split("/")))
                if not os.path.isfile(target):
                    broken_links.append(f"{fn} -> {rel_link}")

    ok = len(missing_media_files) == 0 and len(broken_links) == 0
    report = {
        "ok": ok,
        "archive_dir": archive_dir,
        "conversations": conv_count,
        "total_messages": msg_stats["total_messages"] or 0,
        "sms_count": msg_stats["sms_count"] or 0,
        "mms_count": msg_stats["mms_count"] or 0,
        "min_date": msg_stats["min_date"] or "",
        "max_date": msg_stats["max_date"] or "",
        "attachment_references": att_links_count,
        "unique_db_media": len(db_filenames),
        "unique_disk_media": len(disk_files),
        "missing_media_files": missing_media_files,
        "html_links_checked": checked_links,
        "broken_html_links": broken_links,
        "category_counts": category_counts,
        "exif_summary": exif_summary,
    }

    if write_html_report:
        report_path = os.path.join(archive_dir, "Backup_Verification_Report.html")
        _write_verification_html(report_path, report)
        report["html_report_path"] = report_path

    return report


def _write_verification_html(report_path: str, report: dict) -> None:
    status_badge = (
        '<span class="badge ok">VERIFIED — 0 ERRORS</span>'
        if report["ok"]
        else '<span class="badge fail">ISSUES FOUND</span>'
    )
    cat_rows = "".join(
        f"<tr><td>{html.escape(k)}</td><td class='num'>{v:,}</td></tr>"
        for k, v in report.get("category_counts", {}).items()
    )
    broken_html = ""
    if report["broken_html_links"]:
        items = "".join(f"<li><code>{html.escape(x)}</code></li>" for x in report["broken_html_links"][:50])
        broken_html = f"<h2>Broken Links</h2><ul>{items}</ul>"

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Android Messages Backup Verification Report</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }}
.wrap {{ max-width: 880px; margin: 32px auto; padding: 0 20px; }}
.card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 12px; padding: 20px 24px; margin-bottom: 18px; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-top: 14px; }}
.stat {{ background: #f6f8fa; border-radius: 10px; padding: 12px 14px; }}
.stat .v {{ font-size: 1.4rem; font-weight: 700; }}
.stat .k {{ font-size: 0.8rem; color: #57606a; margin-top: 2px; }}
.badge {{ display: inline-block; padding: 4px 10px; border-radius: 99px; font-size: 0.8rem; font-weight: 700; }}
.badge.ok {{ background: #dafbe1; color: #116329; }}
.badge.fail {{ background: #ffebe9; color: #cf222e; }}
table {{ width: 100%; border-collapse: collapse; margin-top: 10px; }}
th, td {{ padding: 8px 10px; border-bottom: 1px solid #d0d7de; text-align: left; }}
.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>Backup Verification Report</h1>
    <p>{status_badge}</p>
    <p>Date coverage: <strong>{html.escape(report['min_date'] or 'N/A')}</strong> to <strong>{html.escape(report['max_date'] or 'N/A')}</strong></p>
    <div class="grid">
      <div class="stat"><div class="v">{report['conversations']:,}</div><div class="k">Conversations</div></div>
      <div class="stat"><div class="v">{report['total_messages']:,}</div><div class="k">Messages ({report['sms_count']:,} SMS / {report['mms_count']:,} MMS)</div></div>
      <div class="stat"><div class="v">{report['unique_disk_media']:,}</div><div class="k">Unique Media on Disk</div></div>
      <div class="stat"><div class="v">{report['html_links_checked']:,}</div><div class="k">HTML Links Checked</div></div>
      <div class="stat"><div class="v">{len(report['broken_html_links']):,}</div><div class="k">Broken HTML Links</div></div>
      <div class="stat"><div class="v">{len(report['missing_media_files']):,}</div><div class="k">Missing Media Files</div></div>
    </div>
  </div>
  {f'<div class="card"><h2>Media Categories</h2><table><thead><tr><th>Category</th><th class="num">Unique Files</th></tr></thead><tbody>{cat_rows}</tbody></table></div>' if cat_rows else ''}
  {broken_html}
</div>
</body>
</html>
"""
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(doc)
