#!/usr/bin/env python3
"""
Android Messages Backup Archive Viewer Server (Zero External Dependencies).

Runs locally using Python 3's standard library against messages.sqlite (FTS5),
serves flat or categorized media with HTTP 206 Range streaming + browser-friendly
HEIC previews, and works in both Complete Archive mode and Fast Search Bundle
(text-only) mode across macOS, Windows, and Linux.

Can be executed either via the installed package (`ambm view`) or standalone
inside a portable archive bundle (`python3 sms_viewer_server.py --open-browser`).
"""

from __future__ import annotations

import argparse
import datetime
import json
import mimetypes
import os
import re
import socket
import sqlite3
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

UTC_TZ = datetime.timezone.utc

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_static_dir() -> str:
    """Support both standalone bundle layout (./sms_viewer) and package layout (./static/sms_viewer)."""
    candidates = [
        os.path.join(BASE_DIR, "sms_viewer"),
        os.path.join(BASE_DIR, "static", "sms_viewer"),
    ]
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "index.html")):
            return cand
    return candidates[0]


STATIC_DIR = _resolve_static_dir()

mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("audio/amr", ".amr")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("video/3gpp", ".3gp")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("application/pdf", ".pdf")


def resolve_display_timezone(tz_name: Optional[str] = None) -> Tuple[datetime.tzinfo, str]:
    """Return (tzinfo, human_label) for converting stored UTC timestamps to display time."""
    if not tz_name or tz_name.strip().lower() == "local":
        now_local = datetime.datetime.now().astimezone()
        tz = now_local.tzinfo or UTC_TZ
        label = now_local.tzname() or "Local"
        return (tz, label)
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(tz_name.strip())
            return (tz, tz_name.strip())
        except Exception:
            pass
    now_local = datetime.datetime.now().astimezone()
    return (now_local.tzinfo or UTC_TZ, now_local.tzname() or "Local")


def utc_to_local_str(ts_str: str, display_tz: datetime.tzinfo) -> str:
    if not ts_str or ts_str.startswith("0000"):
        return ts_str or ""
    try:
        dt = datetime.datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC_TZ)
        local_dt = dt.astimezone(display_tz)
        return local_dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts_str


def open_readonly_db(db_path: str) -> sqlite3.Connection:
    """Open SQLite safely across macOS/Windows/Linux even if header had WAL mode and no -shm file."""
    file_uri = Path(db_path).resolve().as_uri() + "?mode=ro&immutable=1"
    for target, is_uri in [
        (file_uri, True),
        (db_path, False),
    ]:
        try:
            conn = sqlite3.connect(target, uri=is_uri, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError:
            try:
                conn.close()
            except Exception:
                pass
    raise sqlite3.OperationalError(f"Unable to open database file: {db_path}")


def build_fts_query(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    tokens: List[str] = []
    for match in re.finditer(r'"([^"]+)"|(\S+)', raw):
        phrase, word = match.group(1), match.group(2)
        if phrase is not None:
            cleaned = phrase.replace('"', '""').strip()
            if cleaned:
                tokens.append(f'"{cleaned}"')
        elif word:
            upper = word.upper()
            if upper in ("OR", "AND") and tokens:
                tokens.append(upper)
                continue
            prefix = word.endswith("*") and len(word) > 1
            core = word[:-1] if prefix else word
            core = core.replace('"', '""').strip()
            if not core:
                continue
            tokens.append(f'"{core}"*' if prefix else f'"{core}"')
    while tokens and tokens[-1] in ("AND", "OR"):
        tokens.pop()
    return " ".join(tokens)


def detect_att_columns(conn: sqlite3.Connection) -> set:
    return {r["name"] for r in conn.execute("PRAGMA table_info(attachments)").fetchall()}


def fetch_attachments_map(
    conn: sqlite3.Connection,
    msg_ids: List[int],
    has_enriched: bool,
    display_tz: datetime.tzinfo,
) -> Dict[int, List[dict]]:
    if not msg_ids:
        return {}
    placeholders = ",".join("?" for _ in msg_ids)
    extra = (
        ", category, rel_path, detected_labels, exif_date, has_original_exif, has_gps, gps_lat, gps_lon, camera_model"
        if has_enriched
        else ""
    )
    rows = conn.execute(
        f"""
        SELECT id, message_id, conversation_id, filename, original_name,
               ct_type, size_bytes, timestamp, date_only, sender{extra}
        FROM attachments
        WHERE message_id IN ({placeholders})
        ORDER BY id ASC
        """,
        msg_ids,
    ).fetchall()
    out: Dict[int, List[dict]] = {}
    for r in rows:
        d = dict(r)
        d["timestamp_local"] = utc_to_local_str(d.get("timestamp", ""), display_tz)
        out.setdefault(r["message_id"], []).append(d)
    return out


def media_filter_sql(media_type: str, has_enriched: bool, alias: str = "m") -> Tuple[str, List[str]]:
    mt = (media_type or "all").strip()
    mt_l = mt.lower()
    if mt_l == "any":
        return (f"{alias}.has_media = 1", [])
    if mt_l in ("image", "video", "audio", "pdf"):
        return (
            f"EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = {alias}.id AND a.ct_type = ?)",
            [mt_l],
        )
    if has_enriched and mt.startswith(("1_", "2_", "3_", "4_", "5_", "6_", "7_")):
        return (
            f"EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = {alias}.id AND a.category = ?)",
            [mt],
        )
    return ("", [])


def build_media_index(media_dir: str) -> Dict[str, str]:
    """Map filename -> absolute path across flat or categorized media subfolders."""
    idx: Dict[str, str] = {}
    if not os.path.isdir(media_dir):
        return idx
    for root, _, files in os.walk(media_dir):
        for fn in files:
            idx[fn] = os.path.join(root, fn)
    return idx


def make_handler(
    archive_dir: str,
    db_path: str,
    static_dir: Optional[str] = None,
    timezone_name: Optional[str] = "local",
    title: str = "Android Messages Archive",
    owner_name: str = "Me",
):
    resolved_static_dir = os.path.realpath(static_dir or STATIC_DIR)
    media_dir = os.path.realpath(os.path.join(archive_dir, "media"))
    heic_preview_dir = os.path.realpath(os.path.join(archive_dir, ".heic_previews"))
    summary_path = os.path.join(archive_dir, "summary.json")
    media_index = build_media_index(media_dir)
    has_media_files = len(media_index) > 0
    display_tz, tz_label = resolve_display_timezone(timezone_name)

    conn_check = open_readonly_db(db_path)
    att_cols = detect_att_columns(conn_check)
    has_enriched = "category" in att_cols
    conn_check.close()

    # Scope thread-local DB connections per handler instance so tests & multi-archive servers stay isolated
    thread_local = threading.local()

    def get_db() -> sqlite3.Connection:
        conn = getattr(thread_local, "conn", None)
        if conn is None:
            conn = open_readonly_db(db_path)
            thread_local.conn = conn
        return conn

    class MessagesArchiveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            pass

        def send_json(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_file(self, file_path: str, cache_seconds: int = 0, download_name: Optional[str] = None) -> None:
            if not os.path.isfile(file_path):
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return

            file_size = os.path.getsize(file_path)
            ctype, _ = mimetypes.guess_type(file_path)
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"

            range_header = self.headers.get("Range")
            start = 0
            end = file_size - 1
            status = HTTPStatus.OK

            if range_header and file_size > 0:
                m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
                if m:
                    if m.group(1):
                        start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), file_size - 1)
                    elif not m.group(1):
                        start = max(0, file_size - int(m.group(2) or "0"))
                    if start > end or start >= file_size:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT

            length = max(0, end - start + 1) if file_size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if download_name:
                safe_dl = download_name.replace('"', "").replace("\r", "").replace("\n", "")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_dl}"')
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            if cache_seconds > 0:
                self.send_header("Cache-Control", f"public, max-age={cache_seconds}")
            else:
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            if self.command == "HEAD" or length == 0:
                return

            try:
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            def qparam(name: str, default: str = "") -> str:
                vals = qs.get(name)
                return vals[0] if vals else default

            if path in ("/", "/index.html"):
                self.send_file(os.path.join(resolved_static_dir, "index.html"))
                return

            if path == "/Backup_Verification_Report.html":
                self.send_file(os.path.join(archive_dir, "Backup_Verification_Report.html"))
                return

            if path.startswith("/static/"):
                rel = unquote(path[len("/static/"):])
                target = os.path.realpath(os.path.join(resolved_static_dir, rel))
                if not target.startswith(resolved_static_dir + os.sep):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                self.send_file(target)
                return

            if path.startswith("/media/"):
                rel = unquote(path[len("/media/"):])
                fname = os.path.basename(rel)
                preview_mode = qparam("preview") == "1"
                dl_mode = qparam("download") == "1"

                # Serve browser-compatible JPEG preview for HEIC files when rendering inline
                if preview_mode and fname.lower().endswith((".heic", ".heif")):
                    prev_path = os.path.realpath(
                        os.path.join(heic_preview_dir, os.path.splitext(fname)[0] + ".jpg")
                    )
                    if prev_path.startswith(heic_preview_dir + os.sep) and os.path.isfile(prev_path):
                        self.send_file(prev_path, cache_seconds=86400)
                        return

                target = media_index.get(fname)
                if not target:
                    candidate = os.path.realpath(os.path.join(media_dir, rel))
                    if candidate.startswith(media_dir + os.sep) and os.path.isfile(candidate):
                        target = candidate
                if not target:
                    self.send_error(HTTPStatus.NOT_FOUND, "Media file not found")
                    return
                self.send_file(target, cache_seconds=86400, download_name=fname if dl_mode else None)
                return

            if path == "/api/overview":
                self._handle_overview()
                return

            m = re.match(r"^/api/conversations/(\d+)/timeline$", path)
            if m:
                self._handle_timeline(int(m.group(1)))
                return

            m = re.match(r"^/api/conversations/(\d+)/messages$", path)
            if m:
                self._handle_conv_messages(int(m.group(1)), qparam)
                return

            if path == "/api/search":
                self._handle_search(qparam)
                return

            if path == "/api/media":
                self._handle_media(qparam)
                return

            if path == "/api/coverage":
                self._handle_coverage()
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        def _handle_overview(self) -> None:
            conn = get_db()
            convs = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, slug, title, subtitle, is_group, msg_count, media_count,
                           first_date, last_date, html_file, md_file
                    FROM conversations
                    ORDER BY last_date DESC, msg_count DESC
                    """
                ).fetchall()
            ]
            last_msgs = {}
            for r in conn.execute(
                """
                SELECT m.conversation_id, m.body, m.sender, m.direction, m.has_media, m.media_types, m.timestamp
                FROM messages m
                JOIN (
                    SELECT conversation_id, MAX(id) AS max_id
                    FROM messages
                    GROUP BY conversation_id
                ) lm ON lm.max_id = m.id
                """
            ).fetchall():
                d = dict(r)
                preview = (d["body"] or "").replace("\n", " ").strip()
                if not preview and d["has_media"]:
                    preview = f"Sent {d['media_types'] or 'media'}"
                if d["direction"] == "sent":
                    preview = f"You: {preview}"
                last_msgs[d["conversation_id"]] = {
                    "preview": preview[:110],
                    "last_local": utc_to_local_str(d["timestamp"], display_tz),
                }

            mb_rows = conn.execute(
                "SELECT conversation_id, ct_type, COUNT(*) AS cnt FROM attachments GROUP BY conversation_id, ct_type"
            ).fetchall()
            mb_map: Dict[int, Dict[str, int]] = {}
            for r in mb_rows:
                mb_map.setdefault(r["conversation_id"], {})[r["ct_type"]] = r["cnt"]

            for c in convs:
                c["media_breakdown"] = mb_map.get(c["id"], {})
                lm = last_msgs.get(c["id"], {})
                c["last_preview"] = lm.get("preview", "")
                c["first_date_local"] = utc_to_local_str(c.get("first_date", ""), display_tz)
                c["last_date_local"] = lm.get("last_local") or utc_to_local_str(c.get("last_date", ""), display_tz)

            totals_row = conn.execute(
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

            att_totals = {
                r["ct_type"]: r["cnt"]
                for r in conn.execute("SELECT ct_type, COUNT(*) AS cnt FROM attachments GROUP BY ct_type").fetchall()
            }

            unique_media_count = conn.execute(
                "SELECT COUNT(DISTINCT filename) FROM attachments"
            ).fetchone()[0]

            category_totals = {}
            if has_enriched:
                category_totals = {
                    r["category"]: r["cnt"]
                    for r in conn.execute(
                        "SELECT category, COUNT(DISTINCT filename) AS cnt FROM attachments WHERE category != '' GROUP BY category"
                    ).fetchall()
                }

            summary = {}
            if os.path.isfile(summary_path):
                with open(summary_path, "r", encoding="utf-8") as sf:
                    summary = json.load(sf)

            self.send_json(
                {
                    "title": title,
                    "owner_name": owner_name,
                    "timezone_label": tz_label,
                    "has_media_files": has_media_files,
                    "has_categories": has_enriched,
                    "has_verifier_report": os.path.isfile(
                        os.path.join(archive_dir, "Backup_Verification_Report.html")
                    ),
                    "unique_media_count": unique_media_count,
                    "summary": summary,
                    "totals": dict(totals_row),
                    "attachment_totals": att_totals,
                    "category_totals": category_totals,
                    "conversations": convs,
                }
            )

        def _handle_timeline(self, conv_id: int) -> None:
            conn = get_db()
            rows = conn.execute(
                """
                SELECT year_month, COUNT(*) AS msg_count, SUM(has_media) AS media_msgs
                FROM messages
                WHERE conversation_id = ?
                GROUP BY year_month
                ORDER BY year_month DESC
                """,
                (conv_id,),
            ).fetchall()
            self.send_json({"months": [dict(r) for r in rows]})

        def _handle_conv_messages(self, conv_id: int, qparam) -> None:
            conn = get_db()
            conv_row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            if not conv_row:
                self.send_json({"error": "Conversation not found"}, status=404)
                return

            around_id_raw = qparam("around_id")
            if around_id_raw and around_id_raw.isdigit():
                target_id = int(around_id_raw)
                target = conn.execute(
                    "SELECT id, timestamp FROM messages WHERE id = ? AND conversation_id = ?",
                    (target_id, conv_id),
                ).fetchone()
                if target:
                    before = conn.execute(
                        """
                        SELECT * FROM messages
                        WHERE conversation_id = ?
                          AND (timestamp < ? OR (timestamp = ? AND id < ?))
                        ORDER BY timestamp DESC, id DESC
                        LIMIT 35
                        """,
                        (conv_id, target["timestamp"], target["timestamp"], target_id),
                    ).fetchall()
                    after = conn.execute(
                        """
                        SELECT * FROM messages
                        WHERE conversation_id = ?
                          AND (timestamp > ? OR (timestamp = ? AND id >= ?))
                        ORDER BY timestamp ASC, id ASC
                        LIMIT 40
                        """,
                        (conv_id, target["timestamp"], target["timestamp"], target_id),
                    ).fetchall()
                    ordered = list(reversed(before)) + list(after)
                    att_map = fetch_attachments_map(conn, [r["id"] for r in ordered], has_enriched, display_tz)
                    items = []
                    for r in ordered:
                        d = dict(r)
                        d["timestamp_local"] = utc_to_local_str(d["timestamp"], display_tz)
                        d["date_local"] = d["timestamp_local"][:10]
                        d["attachments"] = att_map.get(r["id"], [])
                        items.append(d)
                    self.send_json(
                        {
                            "conversation": dict(conv_row),
                            "mode": "around",
                            "highlight_id": target_id,
                            "total": conv_row["msg_count"],
                            "page": 1,
                            "pages": 1,
                            "messages": items,
                        }
                    )
                    return

            page = max(1, int(qparam("page", "1") or "1"))
            limit = min(200, max(10, int(qparam("limit", "80") or "80")))
            date_from = qparam("date_from").strip()
            date_to = qparam("date_to").strip()
            year_month = qparam("year_month").strip()
            media_type = qparam("media_type", "all").strip()
            raw_q = qparam("q").strip()
            order = "ASC" if qparam("order", "desc").lower() == "asc" else "DESC"

            where = ["m.conversation_id = ?"]
            params: list = [conv_id]
            joins = ""

            if raw_q:
                fts_q = build_fts_query(raw_q)
                if fts_q:
                    joins = "JOIN messages_fts f ON f.rowid = m.id"
                    where.append("messages_fts MATCH ?")
                    params.append(fts_q)

            if date_from:
                where.append("m.date_only >= ?")
                params.append(date_from)
            if date_to:
                where.append("m.date_only <= ?")
                params.append(date_to)
            if year_month:
                where.append("m.year_month = ?")
                params.append(year_month)

            m_sql, m_params = media_filter_sql(media_type, has_enriched, "m")
            if m_sql:
                where.append(m_sql)
                params.extend(m_params)

            where_clause = " AND ".join(where)
            try:
                total = conn.execute(
                    f"SELECT COUNT(*) FROM messages m {joins} WHERE {where_clause}",
                    params,
                ).fetchone()[0]
                offset = (page - 1) * limit
                rows = conn.execute(
                    f"""
                    SELECT m.*
                    FROM messages m {joins}
                    WHERE {where_clause}
                    ORDER BY m.timestamp {order}, m.id {order}
                    LIMIT ? OFFSET ?
                    """,
                    params + [limit, offset],
                ).fetchall()
            except sqlite3.OperationalError as e:
                self.send_json({"error": f"Query error: {e}"}, status=400)
                return

            ordered_rows = list(reversed(rows)) if order == "DESC" else list(rows)
            att_map = fetch_attachments_map(conn, [r["id"] for r in ordered_rows], has_enriched, display_tz)
            items = []
            for r in ordered_rows:
                d = dict(r)
                d["timestamp_local"] = utc_to_local_str(d["timestamp"], display_tz)
                d["date_local"] = d["timestamp_local"][:10]
                d["attachments"] = att_map.get(r["id"], [])
                items.append(d)

            pages = max(1, (total + limit - 1) // limit)
            self.send_json(
                {
                    "conversation": dict(conv_row),
                    "mode": "paged",
                    "highlight_id": None,
                    "total": total,
                    "page": page,
                    "pages": pages,
                    "limit": limit,
                    "order": order.lower(),
                    "messages": items,
                }
            )

        def _handle_search(self, qparam) -> None:
            conn = get_db()
            raw_q = qparam("q").strip()
            conv_id_str = qparam("conversation_id").strip()
            date_from = qparam("date_from").strip()
            date_to = qparam("date_to").strip()
            media_type = qparam("media_type", "all").strip()
            order = "ASC" if qparam("order", "desc").lower() == "asc" else "DESC"
            page = max(1, int(qparam("page", "1") or "1"))
            limit = min(100, max(10, int(qparam("limit", "40") or "40")))

            where = ["1=1"]
            params: list = []
            joins = "JOIN conversations c ON c.id = m.conversation_id"
            snippet_expr = "substr(m.body, 1, 260)"

            fts_q = build_fts_query(raw_q) if raw_q else ""
            if fts_q:
                joins = "JOIN messages_fts f ON f.rowid = m.id " + joins
                where.append("messages_fts MATCH ?")
                params.append(fts_q)
                snippet_expr = "snippet(messages_fts, 0, '<mark>', '</mark>', ' … ', 28)"

            if conv_id_str.isdigit():
                where.append("m.conversation_id = ?")
                params.append(int(conv_id_str))
            if date_from:
                where.append("m.date_only >= ?")
                params.append(date_from)
            if date_to:
                where.append("m.date_only <= ?")
                params.append(date_to)

            m_sql, m_params = media_filter_sql(media_type, has_enriched, "m")
            if m_sql:
                where.append(m_sql)
                params.extend(m_params)

            where_clause = " AND ".join(where)
            try:
                total = conn.execute(
                    f"SELECT COUNT(*) FROM messages m {joins} WHERE {where_clause}",
                    params,
                ).fetchone()[0]
                offset = (page - 1) * limit
                rows = conn.execute(
                    f"""
                    SELECT
                        m.id, m.conversation_id, m.timestamp, m.date_only,
                        m.kind, m.direction, m.sender, m.subject, m.body,
                        m.has_media, m.media_types,
                        c.title AS conversation_title,
                        c.is_group AS conversation_is_group,
                        {snippet_expr} AS snippet
                    FROM messages m {joins}
                    WHERE {where_clause}
                    ORDER BY m.timestamp {order}, m.id {order}
                    LIMIT ? OFFSET ?
                    """,
                    params + [limit, offset],
                ).fetchall()
            except sqlite3.OperationalError as e:
                self.send_json({"error": f"Search error: {e}"}, status=400)
                return

            att_map = fetch_attachments_map(conn, [r["id"] for r in rows], has_enriched, display_tz)
            results = []
            for r in rows:
                d = dict(r)
                d["timestamp_local"] = utc_to_local_str(d["timestamp"], display_tz)
                d["attachments"] = att_map.get(r["id"], [])
                results.append(d)

            pages = max(1, (total + limit - 1) // limit)
            self.send_json(
                {
                    "query": raw_q,
                    "total": total,
                    "page": page,
                    "pages": pages,
                    "results": results,
                }
            )

        def _handle_media(self, qparam) -> None:
            conn = get_db()
            conv_id_str = qparam("conversation_id").strip()
            ct_type = qparam("ct_type", "all").strip().lower()
            category = qparam("category", "all").strip()
            date_from = qparam("date_from").strip()
            date_to = qparam("date_to").strip()
            raw_q = qparam("q").strip()
            order = "ASC" if qparam("order", "desc").lower() == "asc" else "DESC"
            page = max(1, int(qparam("page", "1") or "1"))
            limit = min(120, max(12, int(qparam("limit", "48") or "48")))

            where = ["1=1"]
            params: list = []
            joins = (
                "JOIN messages m ON m.id = a.message_id "
                "JOIN conversations c ON c.id = a.conversation_id"
            )

            if raw_q:
                fts_q = build_fts_query(raw_q)
                if fts_q:
                    joins = "JOIN messages_fts f ON f.rowid = a.message_id " + joins
                    where.append("messages_fts MATCH ?")
                    params.append(fts_q)

            if conv_id_str.isdigit():
                where.append("a.conversation_id = ?")
                params.append(int(conv_id_str))
            if ct_type in ("image", "video", "audio", "pdf"):
                where.append("a.ct_type = ?")
                params.append(ct_type)
            if has_enriched and category and category != "all":
                where.append("a.category = ?")
                params.append(category)
            if date_from:
                where.append("a.date_only >= ?")
                params.append(date_from)
            if date_to:
                where.append("a.date_only <= ?")
                params.append(date_to)

            extra_cols = (
                ", a.category, a.rel_path, a.detected_labels, a.exif_date, a.has_original_exif, a.has_gps, a.gps_lat, a.gps_lon, a.camera_model"
                if has_enriched
                else ""
            )

            where_clause = " AND ".join(where)
            try:
                total = conn.execute(
                    f"SELECT COUNT(*) FROM attachments a {joins} WHERE {where_clause}",
                    params,
                ).fetchone()[0]
                offset = (page - 1) * limit
                rows = conn.execute(
                    f"""
                    SELECT
                        a.id, a.message_id, a.conversation_id, a.filename, a.original_name,
                        a.ct_type, a.size_bytes, a.timestamp, a.date_only, a.sender{extra_cols},
                        m.body AS message_body, m.direction,
                        c.title AS conversation_title
                    FROM attachments a {joins}
                    WHERE {where_clause}
                    ORDER BY a.timestamp {order}, a.id {order}
                    LIMIT ? OFFSET ?
                    """,
                    params + [limit, offset],
                ).fetchall()
            except sqlite3.OperationalError as e:
                self.send_json({"error": f"Media query error: {e}"}, status=400)
                return

            items = []
            for r in rows:
                d = dict(r)
                d["timestamp_local"] = utc_to_local_str(d["timestamp"], display_tz)
                items.append(d)

            pages = max(1, (total + limit - 1) // limit)
            self.send_json({"total": total, "page": page, "pages": pages, "items": items})

        def _handle_coverage(self) -> None:
            conn = get_db()
            by_year = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT substr(date_only, 1, 4) AS year,
                           COUNT(*) AS msg_count,
                           SUM(CASE WHEN kind = 'sms' THEN 1 ELSE 0 END) AS sms_count,
                           SUM(CASE WHEN kind = 'mms' THEN 1 ELSE 0 END) AS mms_count,
                           SUM(has_media) AS media_msgs
                    FROM messages
                    WHERE date_only != '0000-00-00'
                    GROUP BY year ORDER BY year ASC
                    """
                ).fetchall()
            ]
            att_by_year = conn.execute(
                """
                SELECT substr(date_only, 1, 4) AS year, ct_type, COUNT(*) AS cnt
                FROM attachments
                WHERE date_only != '0000-00-00'
                GROUP BY year, ct_type
                """
            ).fetchall()
            ay_map: Dict[str, Dict[str, int]] = {}
            for r in att_by_year:
                ay_map.setdefault(r["year"], {})[r["ct_type"]] = r["cnt"]
            for row in by_year:
                row["attachments"] = ay_map.get(row["year"], {})

            per_conv_years = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT c.id AS conversation_id, c.title, c.is_group,
                           substr(m.date_only, 1, 4) AS year,
                           COUNT(*) AS msg_count, SUM(m.has_media) AS media_msgs
                    FROM messages m
                    JOIN conversations c ON c.id = m.conversation_id
                    WHERE m.date_only != '0000-00-00'
                    GROUP BY c.id, year
                    ORDER BY c.msg_count DESC, year ASC
                    """
                ).fetchall()
            ]
            self.send_json({"by_year": by_year, "per_conversation_years": per_conv_years})

    return MessagesArchiveHandler


def find_free_port(preferred: int, host: str = "127.0.0.1") -> int:
    if preferred == 0:
        return 0
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    return 0


def run_server(
    archive_dir: str,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
    timezone_name: Optional[str] = "local",
    title: str = "Android Messages Archive",
    owner_name: str = "Me",
) -> int:
    archive_dir = os.path.abspath(archive_dir)
    db_path = os.path.join(archive_dir, "messages.sqlite")
    if not os.path.isfile(db_path):
        raise FileNotFoundError(
            f"Could not find messages.sqlite in {archive_dir}. Run `ambm build-db` first."
        )

    chosen_port = find_free_port(port, host)
    handler_cls = make_handler(
        archive_dir=archive_dir,
        db_path=db_path,
        timezone_name=timezone_name,
        title=title,
        owner_name=owner_name,
    )
    server = ThreadingHTTPServer((host, chosen_port), handler_cls)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"\n  {title} Viewer is running!", flush=True)
    print(f"  Open in your browser: {url}", flush=True)
    print("  Press Ctrl+C (or close this window) to stop.\n", flush=True)

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Android Messages Backup Archive Viewer")
    parser.add_argument("--archive-dir", default=BASE_DIR, help="Directory containing messages.sqlite and media/")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timezone", default="local", help="Display timezone (IANA name or 'local')")
    parser.add_argument("--title", default="Android Messages Archive", help="Title shown in the viewer UI")
    parser.add_argument("--owner-name", default="Me", help="Display label for sent messages in search results")
    parser.add_argument("--open-browser", action="store_true", help="Automatically open default web browser")
    args = parser.parse_args()

    return run_server(
        archive_dir=args.archive_dir,
        host=args.host,
        port=args.port,
        open_browser=args.open_browser,
        timezone_name=args.timezone,
        title=args.title,
        owner_name=args.owner_name,
    )


if __name__ == "__main__":
    raise SystemExit(main())
