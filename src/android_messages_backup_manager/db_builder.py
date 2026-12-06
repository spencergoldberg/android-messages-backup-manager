"""
Build a queryable SQLite database with FTS5 full-text search (messages.sqlite)
from extracted SMS/MMS conversation HTML files and media directory.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from typing import Dict, List
from urllib.parse import unquote

import lxml.html


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=DELETE;
        PRAGMA synchronous=NORMAL;

        DROP TABLE IF EXISTS messages_fts;
        DROP TABLE IF EXISTS attachments;
        DROP TABLE IF EXISTS messages;
        DROP TABLE IF EXISTS conversations;

        CREATE TABLE conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            subtitle TEXT,
            is_group INTEGER NOT NULL DEFAULT 0,
            msg_count INTEGER NOT NULL DEFAULT 0,
            media_count INTEGER NOT NULL DEFAULT 0,
            first_date TEXT,
            last_date TEXT,
            html_file TEXT,
            md_file TEXT
        );

        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL REFERENCES conversations(id),
            timestamp TEXT NOT NULL,
            date_only TEXT NOT NULL,
            year_month TEXT NOT NULL,
            kind TEXT NOT NULL,
            direction TEXT NOT NULL,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            has_media INTEGER NOT NULL DEFAULT 0,
            media_types TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER NOT NULL REFERENCES messages(id),
            conversation_id INTEGER NOT NULL REFERENCES conversations(id),
            filename TEXT NOT NULL,
            original_name TEXT NOT NULL DEFAULT '',
            ct_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            timestamp TEXT NOT NULL,
            date_only TEXT NOT NULL,
            sender TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE messages_fts USING fts5(
            body,
            subject,
            sender,
            attachment_names,
            tokenize='unicode61'
        );
        """
    )


def parse_index(index_path: str) -> List[dict]:
    with open(index_path, "r", encoding="utf-8") as f:
        doc = lxml.html.fromstring(f.read())

    rows: List[dict] = []
    for tr in doc.xpath("//tbody[@id='tbody']/tr"):
        a = tr.xpath(".//a[@class='thread-link']")
        if not a:
            continue
        href = unquote(a[0].get("href", ""))
        title = (a[0].text_content() or "").strip()
        sub_el = tr.xpath(".//div[@class='sub']")
        subtitle = (sub_el[0].text_content() or "").strip() if sub_el else ""
        is_group = 1 if tr.xpath(".//span[@class='badge']") else 0
        slug = os.path.splitext(os.path.basename(href))[0]
        rows.append(
            {
                "slug": slug,
                "title": title,
                "subtitle": subtitle,
                "is_group": is_group,
                "html_file": href,
                "md_file": f"conversations_md/{slug}.md",
            }
        )
    return rows


def _scan_media_sizes(media_dir: str) -> Dict[str, int]:
    """Scan flat or categorized media/ directories and map filename -> byte size."""
    media_sizes: Dict[str, int] = {}
    if not os.path.isdir(media_dir):
        return media_sizes
    for root, _, files in os.walk(media_dir):
        for fn in files:
            full = os.path.join(root, fn)
            try:
                media_sizes[fn] = os.path.getsize(full)
            except OSError:
                pass
    return media_sizes


def build_database(extracted_dir: str, db_path: str | None = None) -> dict:
    """Build messages.sqlite (with FTS5 index) from an extracted SMS/MMS directory."""
    start = time.time()
    extracted_dir = os.path.abspath(extracted_dir)
    if db_path is None:
        db_path = os.path.join(extracted_dir, "messages.sqlite")
    else:
        db_path = os.path.abspath(db_path)

    index_path = os.path.join(extracted_dir, "index.html")
    media_dir = os.path.join(extracted_dir, "media")

    if not os.path.isfile(index_path):
        raise FileNotFoundError(f"Missing index.html at {index_path}")

    conv_list = parse_index(index_path)
    media_sizes = _scan_media_sizes(media_dir)

    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    tmp_db = db_path + ".tmp"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    conn = sqlite3.connect(tmp_db)
    try:
        init_schema(conn)

        total_msgs = 0
        total_atts = 0

        for conv in conv_list:
            html_path = os.path.join(extracted_dir, *conv["html_file"].split("/"))
            if not os.path.isfile(html_path):
                continue

            cur = conn.execute(
                """
                INSERT INTO conversations (slug, title, subtitle, is_group, html_file, md_file)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    conv["slug"],
                    conv["title"],
                    conv["subtitle"],
                    conv["is_group"],
                    conv["html_file"],
                    conv["md_file"],
                ),
            )
            conv_id = cur.lastrowid

            with open(html_path, "r", encoding="utf-8") as f:
                doc = lxml.html.fromstring(f.read())

            msg_count = 0
            media_count = 0
            first_date = None
            last_date = None

            msg_rows = []
            att_rows = []
            fts_rows = []

            next_msg_id = total_msgs + 1

            for row_el in doc.xpath("//main[@id='messages']/div[contains(@class,'msg-row')]"):
                classes = (row_el.get("class") or "").split()
                if "sent" in classes:
                    direction = "sent"
                elif "received" in classes:
                    direction = "received"
                else:
                    direction = "other"

                sender_el = row_el.xpath("./div[@class='sender']")
                if sender_el:
                    sender = (sender_el[0].text_content() or "").strip()
                elif direction == "sent":
                    sender = "Me"
                else:
                    sender = conv["title"]

                time_el = row_el.xpath("./div[@class='time']")
                time_raw = (time_el[0].text_content() or "").strip() if time_el else ""
                kind = "mms" if "MMS" in time_raw else "sms"
                ts_match = re.match(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", time_raw)
                timestamp = ts_match.group(1) if ts_match else time_raw.split("·")[0].strip()
                date_only = timestamp[:10] if len(timestamp) >= 10 and timestamp[4:5] == "-" else "0000-00-00"
                year_month = timestamp[:7] if len(timestamp) >= 7 and timestamp[4:5] == "-" else "0000-00"

                if date_only != "0000-00-00":
                    if first_date is None or timestamp < first_date:
                        first_date = timestamp
                    if last_date is None or timestamp > last_date:
                        last_date = timestamp

                bubble = row_el.xpath("./div[@class='bubble']")
                subject = ""
                body = ""
                atts = []
                if bubble:
                    b = bubble[0]
                    sub_el = b.xpath("./div[@class='subject']")
                    if sub_el:
                        subject = (sub_el[0].text_content() or "").strip()
                        if subject.startswith("Subject:"):
                            subject = subject[len("Subject:"):].strip()

                    body_el = b.xpath("./div[@class='body']")
                    if body_el:
                        raw_body = body_el[0].text_content() or ""
                        if raw_body != "(empty message)":
                            body = raw_body

                    for att_el in b.xpath("./div[contains(@class,'att')]"):
                        att_cls = (att_el.get("class") or "").split()
                        if "att-image" in att_cls:
                            ct_type = "image"
                        elif "att-video" in att_cls:
                            ct_type = "video"
                        elif "att-audio" in att_cls:
                            ct_type = "audio"
                        else:
                            ct_type = "pdf"

                        link_el = att_el.xpath(".//a[@href]")
                        if not link_el:
                            continue
                        href = unquote(link_el[0].get("href", ""))
                        filename = os.path.basename(href)

                        cap_a = att_el.xpath(".//div[@class='att-caption']/a")
                        if cap_a:
                            orig_name = (cap_a[0].text_content() or "").strip()
                        else:
                            orig_name = (link_el[0].text_content() or "").replace("📎", "").strip()

                        if ct_type == "pdf" and not filename.lower().endswith(".pdf"):
                            ct_type = "file"

                        atts.append(
                            (
                                next_msg_id,
                                conv_id,
                                filename,
                                orig_name or filename,
                                ct_type,
                                media_sizes.get(filename, 0),
                                timestamp,
                                date_only,
                                sender,
                            )
                        )

                media_types_str = ",".join(sorted({a[4] for a in atts}))
                att_names_str = " ".join(
                    dict.fromkeys([a[2] for a in atts] + [a[3] for a in atts])
                )

                msg_rows.append(
                    (
                        next_msg_id,
                        conv_id,
                        timestamp,
                        date_only,
                        year_month,
                        kind,
                        direction,
                        sender,
                        subject,
                        body,
                        1 if atts else 0,
                        media_types_str,
                    )
                )
                att_rows.extend(atts)
                fts_rows.append((next_msg_id, body, subject, sender, att_names_str))

                next_msg_id += 1
                msg_count += 1
                media_count += len(atts)

            conn.executemany(
                """
                INSERT INTO messages (
                    id, conversation_id, timestamp, date_only, year_month,
                    kind, direction, sender, subject, body, has_media, media_types
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                msg_rows,
            )
            conn.executemany(
                """
                INSERT INTO attachments (
                    message_id, conversation_id, filename, original_name,
                    ct_type, size_bytes, timestamp, date_only, sender
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                att_rows,
            )
            conn.executemany(
                """
                INSERT INTO messages_fts (rowid, body, subject, sender, attachment_names)
                VALUES (?, ?, ?, ?, ?)
                """,
                fts_rows,
            )
            conn.execute(
                """
                UPDATE conversations
                SET msg_count = ?, media_count = ?, first_date = ?, last_date = ?
                WHERE id = ?
                """,
                (msg_count, media_count, first_date or "", last_date or "", conv_id),
            )

            total_msgs += msg_count
            total_atts += media_count

        conn.executescript(
            """
            CREATE INDEX idx_msg_conv_ts ON messages (conversation_id, timestamp, id);
            CREATE INDEX idx_msg_date ON messages (date_only);
            CREATE INDEX idx_msg_ym ON messages (conversation_id, year_month);
            CREATE INDEX idx_msg_media ON messages (conversation_id, has_media, timestamp);
            CREATE INDEX idx_att_msg ON attachments (message_id);
            CREATE INDEX idx_att_conv_type_ts ON attachments (conversation_id, ct_type, timestamp);
            CREATE INDEX idx_att_type_date ON attachments (ct_type, date_only, timestamp);
            INSERT INTO messages_fts(messages_fts) VALUES('optimize');
            """
        )
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_db, db_path)

    elapsed = time.time() - start
    return {
        "db_path": db_path,
        "conversations": len(conv_list),
        "messages": total_msgs,
        "attachments": total_atts,
        "db_size_mb": round(os.path.getsize(db_path) / (1024 * 1024), 2),
        "elapsed_seconds": round(elapsed, 2),
    }
