"""
Single-pass streaming extractor for SMS Backup & Restore XML archives.

Extracts SMS, MMS, and Google Messages RCS conversations into per-conversation
HTML and Markdown transcripts along with hash-deduplicated MMS media files.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import html
import json
import os
import random
import re
import sqlite3
import string
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import quote

import lxml.etree

CONTENT_TYPES: Set[str] = {"image", "video", "audio", "application"}

IMAGE_SUBTYPES: Set[str] = {
    "avif", "bmp", "gif", "heic", "heif", "jpeg", "jpg", "pjpeg", "png",
    "svg+xml", "tiff", "webp", "x-icon", "x-ms-bmp", "*",
}
VIDEO_SUBTYPES: Set[str] = {
    "3gpp", "3gpp2", "avi", "mov", "mp4", "mp4v-es", "mpeg", "ogg",
    "quicktime", "webm", "x-flv", "x-m4v", "x-matroska", "x-ms-wmv", "*",
}
AUDIO_SUBTYPES: Set[str] = {
    "3gpp", "3gpp2", "aac", "amr", "amr-wb", "flac", "m4a", "mp3", "mp4",
    "mpeg", "ogg", "opus", "vnd.qcelp", "wav", "webm", "x-aac", "x-m4a",
    "x-mpeg", "x-wav", "*",
}
APPLICATION_SUBTYPES: Set[str] = {"pdf", "x-pdf"}

MAX_MEDIA_FILENAME_LEN = 180
MAX_MEDIA_FULLPATH_LEN = 240


def _format_filename_timestamp_utc(ts_ms: int) -> str:
    """Format epoch milliseconds in UTC as YYYYMMDD-HHMMSS for cross-platform filenames."""
    if ts_ms <= 0:
        return "00000000-000000"
    try:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc)
        return dt.strftime("%Y%m%d-%H%M%S")
    except (ValueError, OverflowError, OSError):
        return "00000000-000000"


def _fit_media_filename(directory: str, filename: str) -> str:
    """Ensure a media filename respects Windows MAX_PATH and per-segment limits."""
    full_path = os.path.join(directory, filename)
    if len(filename) <= MAX_MEDIA_FILENAME_LEN and len(full_path) <= MAX_MEDIA_FULLPATH_LEN:
        return filename
    stem, ext = os.path.splitext(filename)
    digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:10]
    avail = max(12, min(MAX_MEDIA_FILENAME_LEN, MAX_MEDIA_FULLPATH_LEN - len(directory) - 1) - len(ext) - len(digest) - 1)
    candidate = f"{stem[:avail]}_{digest}{ext}"
    if len(os.path.join(directory, candidate)) > MAX_MEDIA_FULLPATH_LEN:
        candidate = f"{digest}{ext}"
    return candidate


def _allocate_unique_path(directory: str, filename: str) -> str:
    """Return a non-existing path inside directory by appending a numeric suffix on collision."""
    stem, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    counter = 1
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{stem}_{counter}{ext}")
        counter += 1
    return candidate

SMS_TYPE_LABELS = {
    "1": "received",
    "2": "sent",
    "3": "draft",
    "4": "outbox",
    "5": "failed",
    "6": "queued",
}

MMS_BOX_LABELS = {
    "1": "received",
    "2": "sent",
    "3": "draft",
    "4": "outbox",
    "5": "failed",
}

SUBTYPE_TO_EXT = {
    "jpeg": "jpg",
    "pjpeg": "jpg",
    "jpg": "jpg",
    "png": "png",
    "gif": "gif",
    "webp": "webp",
    "bmp": "bmp",
    "x-ms-bmp": "bmp",
    "heic": "heic",
    "heif": "heif",
    "avif": "avif",
    "tiff": "tiff",
    "x-icon": "ico",
    "svg+xml": "svg",
    "mp4": "mp4",
    "mp4v-es": "mp4",
    "quicktime": "mov",
    "mov": "mov",
    "3gpp": "3gp",
    "3gpp2": "3g2",
    "avi": "avi",
    "mpeg": "mpg",
    "ogg": "ogg",
    "webm": "webm",
    "x-ms-wmv": "wmv",
    "x-flv": "flv",
    "x-matroska": "mkv",
    "x-m4v": "m4v",
    "amr": "amr",
    "amr-wb": "awb",
    "aac": "aac",
    "x-aac": "aac",
    "flac": "flac",
    "m4a": "m4a",
    "x-m4a": "m4a",
    "mp3": "mp3",
    "x-mpeg": "mp3",
    "wav": "wav",
    "x-wav": "wav",
    "opus": "opus",
    "vnd.qcelp": "qcp",
    "pdf": "pdf",
    "x-pdf": "pdf",
}

AUDIO_SUBTYPE_TO_EXT = {
    "mp4": "m4a",
    "mpeg": "mp3",
    "3gpp": "3gp",
    "ogg": "ogg",
    "webm": "weba",
}

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


@dataclass
class ExtractionStats:
    xml_files_processed: int = 0
    sms_count: int = 0
    mms_count: int = 0
    duplicate_messages_skipped: int = 0
    media_references: int = 0
    media_unique_saved: int = 0
    media_duplicates_reused: int = 0
    media_empty_skipped: int = 0
    media_errors: int = 0
    conversations_count: int = 0
    media_by_category: Dict[str, int] = field(default_factory=lambda: Counter())
    skipped_mime_types: Dict[str, int] = field(default_factory=lambda: Counter())
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "xml_files_processed": self.xml_files_processed,
            "sms_count": self.sms_count,
            "mms_count": self.mms_count,
            "total_messages": self.sms_count + self.mms_count,
            "duplicate_messages_skipped": self.duplicate_messages_skipped,
            "media_references": self.media_references,
            "media_unique_saved": self.media_unique_saved,
            "media_duplicates_reused": self.media_duplicates_reused,
            "media_empty_skipped": self.media_empty_skipped,
            "media_errors": self.media_errors,
            "conversations_count": self.conversations_count,
            "media_by_category": dict(self.media_by_category),
            "skipped_mime_types": dict(self.skipped_mime_types),
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


def parse_epoch_ms(raw_date: Optional[str]) -> int:
    """Parse an SMS Backup & Restore date attribute into epoch milliseconds."""
    if not raw_date:
        return 0
    try:
        val = int(raw_date)
    except (ValueError, TypeError):
        return 0
    # Guard against timestamps stored in seconds rather than milliseconds
    if 0 < val < 100_000_000_000:
        val *= 1000
    return val


def format_timestamp_ms(ts_ms: int, fallback_readable: str = "") -> Tuple[str, str, str]:
    """Return canonical UTC (date_heading, time_str, iso_str) for an epoch-ms timestamp."""
    if ts_ms > 0:
        try:
            dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc)
            return (
                dt.strftime("%B %d, %Y"),
                dt.strftime("%Y-%m-%d %H:%M:%S"),
                dt.isoformat(timespec="seconds"),
            )
        except (OverflowError, OSError, ValueError):
            pass
    if fallback_readable:
        return ("Unknown Date", fallback_readable, fallback_readable)
    return ("Unknown Date", "Unknown Time", "")


def normalize_single_address(address: str) -> str:
    """Canonicalize a phone number, short code, email, or sender ID."""
    if not address:
        return "unknown"
    addr = address.strip()
    if not addr or addr.lower() in ("null", "insert-address-token", "unknown"):
        return "unknown"
    if "@" in addr:
        return addr.lower()
    # Keep alphanumeric sender IDs (e.g. "Google", "UBER") intact
    if any(ch.isalpha() for ch in addr):
        return addr

    has_plus = addr.startswith("+")
    digits = "".join(ch for ch in addr if ch.isdigit())
    if not digits:
        return addr

    # Standardize US/NANP 10-digit and 11-digit numbers starting with 1
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if has_plus:
        return f"+{digits}"
    return digits


def normalize_thread_key(address: str) -> Tuple[str, List[str], bool]:
    """
    Build a canonical conversation key from an SMS/MMS address attribute.
    Group MMS addresses use '~' as separator in SMS Backup & Restore XML.
    Returns (thread_key, canonical_participants, is_group).
    """
    if not address or address.strip().lower() in ("null", ""):
        return ("unknown", ["unknown"], False)

    raw_parts = [p.strip() for p in address.split("~") if p.strip()]
    participants: List[str] = []
    seen: Set[str] = set()
    for part in raw_parts:
        norm = normalize_single_address(part)
        if norm == "unknown" and len(raw_parts) > 1:
            continue
        if norm not in seen:
            seen.add(norm)
            participants.append(norm)

    if not participants:
        return ("unknown", ["unknown"], False)

    if len(participants) == 1:
        return (participants[0], participants, False)

    participants_sorted = sorted(participants)
    return ("~".join(participants_sorted), participants_sorted, True)


def sniff_extension(data: bytes, ct_type: str, ct_subtype: str) -> str:
    """Determine a reliable file extension from MIME subtype or magic bytes."""
    if ct_type == "audio" and ct_subtype in AUDIO_SUBTYPE_TO_EXT:
        return AUDIO_SUBTYPE_TO_EXT[ct_subtype]
    if ct_subtype and ct_subtype != "*" and ct_subtype in SUBTYPE_TO_EXT:
        return SUBTYPE_TO_EXT[ct_subtype]

    # Magic-byte sniffing fallback (especially useful for image/* or missing ext)
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "wav"
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"#!AMR"):
        return "amr"
    if data.startswith(b"OggS"):
        return "ogg"
    if data.startswith(b"fLaC"):
        return "flac"
    if data.startswith(b"BM"):
        return "bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "heic"
        if brand == b"avif":
            return "avif"
        if brand in (b"M4A ", b"M4B "):
            return "m4a"
        if brand == b"qt  ":
            return "mov"
        return "mp4"

    cleaned = re.sub(r"[^a-z0-9]", "", ct_subtype.lower())
    return cleaned if cleaned else "bin"


def sanitize_filename_component(name: str, max_len: int = 80) -> str:
    """Sanitize an arbitrary string so it is safe as a single cross-platform path segment."""
    if not name:
        return ""
    # Extract basename in case cl contains slashes/paths
    name = name.replace("\\", "/")
    name = os.path.basename(name)
    # Strip query strings if cl was a URL
    name = name.split("?")[0].split("#")[0]
    # Replace unsafe filesystem chars
    name = re.sub(r"[^\w.\- ]+", "_", name).strip(" .")
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r"_+", "_", name)
    if len(name) > max_len:
        base, ext = os.path.splitext(name)
        name = base[: max(1, max_len - len(ext))] + ext
    stem = os.path.splitext(name)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        name = f"_{name}"
    return name


def clean_utf8(text: Optional[str]) -> str:
    """Ensure text contains no lone UTF-16 surrogates that could fail UTF-8 encoding."""
    if not text:
        return ""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def is_valid_contact_name(name: Optional[str]) -> bool:
    if not name:
        return False
    cleaned = name.strip()
    return cleaned not in ("", "(Unknown)", "null", "Unknown", "insert-address-token")


def is_supported_media(
    ct_type: str,
    ct_subtype: str,
    process_image: bool,
    process_video: bool,
    process_audio: bool,
    process_pdf: bool,
) -> bool:
    if ct_type not in CONTENT_TYPES:
        return False
    if ct_type == "image":
        return process_image and ct_subtype in IMAGE_SUBTYPES
    if ct_type == "video":
        return process_video and ct_subtype in VIDEO_SUBTYPES
    if ct_type == "audio":
        return process_audio and ct_subtype in AUDIO_SUBTYPES
    if ct_type == "application":
        return process_pdf and ct_subtype in APPLICATION_SUBTYPES
    return False


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _init_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_key TEXT NOT NULL,
            is_group INTEGER NOT NULL,
            timestamp_ms INTEGER NOT NULL,
            readable_date TEXT,
            kind TEXT NOT NULL,
            direction TEXT NOT NULL,
            sender_address TEXT,
            contact_name TEXT,
            subject TEXT,
            body TEXT,
            attachments_json TEXT,
            dedup_key TEXT UNIQUE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE thread_names (
            thread_key TEXT PRIMARY KEY,
            contact_name TEXT
        )
        """
    )
    return conn


def _collect_xml_files(input_path: str) -> List[str]:
    if os.path.isfile(input_path):
        return [input_path]
    if not os.path.isdir(input_path):
        raise FileNotFoundError(f"Input path does not exist: {input_path}")
    xml_files = [
        os.path.join(input_path, f)
        for f in sorted(os.listdir(input_path))
        if f.endswith(".xml") and f.startswith("sms")
    ]
    if not xml_files:
        # Fallback: include any .xml file if none start with sms
        xml_files = [
            os.path.join(input_path, f)
            for f in sorted(os.listdir(input_path))
            if f.endswith(".xml")
        ]
    return xml_files


def _clear_element(elem: lxml.etree._Element) -> None:
    """Clear an lxml element and prune already-processed preceding siblings."""
    elem.clear()
    parent = elem.getparent()
    if parent is not None:
        while elem.getprevious() is not None:
            del parent[0]


def _save_media_part(
    data_b64: str,
    ct_type: str,
    ct_subtype: str,
    raw_cl: str,
    raw_name: str,
    raw_fn: str,
    mms_date_ms: int,
    mms_address: str,
    media_dir: str,
    hash_to_filename: Dict[str, str],
    stats: ExtractionStats,
) -> Optional[dict]:
    """Decode, hash-deduplicate, and save a single MMS media <part>."""
    if not data_b64:
        stats.media_empty_skipped += 1
        return None

    try:
        raw_bytes = base64.b64decode(data_b64, validate=False)
    except (binascii.Error, ValueError):
        stats.media_errors += 1
        return None

    if not raw_bytes:
        stats.media_empty_skipped += 1
        return None

    content_hash = hashlib.md5(raw_bytes).hexdigest()
    stats.media_references += 1

    # Pick display/original filename
    raw_candidate = ""
    for candidate in (raw_cl, raw_fn, raw_name):
        if candidate and candidate.strip().lower() not in ("null", ""):
            raw_candidate = candidate.strip()
            break

    if content_hash in hash_to_filename:
        existing_filename = hash_to_filename[content_hash]
        stats.media_duplicates_reused += 1
        return {
            "filename": existing_filename,
            "ct": f"{ct_type}/{ct_subtype}",
            "ct_type": ct_type,
            "size_bytes": len(raw_bytes),
            "original_name": raw_candidate or existing_filename,
            "deduplicated": True,
        }

    ext = sniff_extension(raw_bytes, ct_type, ct_subtype)
    sanitized_cl = sanitize_filename_component(raw_candidate)
    if not sanitized_cl or sanitized_cl.lower() == "null":
        sanitized_cl = "".join(random.sample(string.ascii_letters, 10)) + f".{ext}"
    elif "." not in sanitized_cl:
        sanitized_cl = f"{sanitized_cl}.{ext}"
    elif sanitized_cl.endswith(".*"):
        sanitized_cl = sanitized_cl[:-1] + ext

    date_prefix = _format_filename_timestamp_utc(mms_date_ms)
    clean_phone = "".join(c for c in (mms_address or "") if c.isdigit())[:20] or "unknown"
    base_name = f"{date_prefix}_{clean_phone}_{sanitized_cl}"
    target_filename = _fit_media_filename(media_dir, base_name)
    output_file_path = _allocate_unique_path(media_dir, target_filename)
    final_filename = os.path.basename(output_file_path)

    with open(output_file_path, "wb") as out_f:
        out_f.write(raw_bytes)

    # Set file mtime to the message timestamp so photos keep their message date
    if mms_date_ms > 0:
        try:
            ts_sec = mms_date_ms / 1000.0
            os.utime(output_file_path, (ts_sec, ts_sec))
        except OSError:
            pass

    hash_to_filename[content_hash] = final_filename
    stats.media_unique_saved += 1
    stats.media_by_category[ct_type] += 1

    return {
        "filename": final_filename,
        "ct": f"{ct_type}/{ct_subtype}",
        "ct_type": ct_type,
        "size_bytes": len(raw_bytes),
        "original_name": raw_candidate or final_filename,
        "deduplicated": False,
    }


def _make_thread_filename(
    thread_key: str,
    display_title: str,
    used_stems: Set[str],
    is_group: bool = False,
) -> str:
    """Create a unique, filesystem-safe stem for a conversation file."""
    safe_title = sanitize_filename_component(display_title, max_len=65)
    if not safe_title:
        safe_title = "conversation"
    if thread_key.endswith("@rcs.google.com"):
        short_hash = hashlib.md5(thread_key.encode("utf-8")).hexdigest()[:8]
        stem = f"RCS_Group_{safe_title}_{short_hash}"
    elif is_group or "~" in thread_key:
        short_hash = hashlib.md5(thread_key.encode("utf-8")).hexdigest()[:8]
        stem = f"Group_{safe_title}_{short_hash}"
    else:
        safe_key = sanitize_filename_component(thread_key, max_len=30)
        if safe_key and safe_key not in safe_title:
            stem = f"{safe_title}_{safe_key}"
        else:
            stem = safe_title

    stem = stem[:100].strip("._") or "conversation"
    candidate = stem
    i = 1
    while candidate.lower() in used_stems:
        candidate = f"{stem}_{i}"
        i += 1
    used_stems.add(candidate.lower())
    return candidate


def _resolve_display_title(
    thread_key: str,
    is_group: bool,
    thread_contact_name: Optional[str],
    phone_to_name: Dict[str, str],
    observed_senders: Optional[List[str]] = None,
) -> Tuple[str, str]:
    """Return (display_title, subtitle_participants) for a thread."""
    if thread_key.endswith("@rcs.google.com"):
        participants = [p for p in (observed_senders or []) if p not in ("me", "unknown")]
        resolved = [phone_to_name.get(p, p) for p in participants]
        if is_valid_contact_name(thread_contact_name) and "(Unknown)" not in (thread_contact_name or ""):
            title = (thread_contact_name or "").strip()
        elif resolved:
            if len(resolved) <= 3:
                title = ", ".join(resolved)
            else:
                title = f"{', '.join(resolved[:3])} +{len(resolved) - 3} others"
        else:
            title = f"RCS Chat ({thread_key[:12]}...)"
        subtitle_parts = [
            f"{phone_to_name[p]} ({p})" if p in phone_to_name else p for p in participants
        ]
        subtitle = ", ".join(subtitle_parts) + " [RCS]" if subtitle_parts else thread_key
        return (title, subtitle)

    if not is_group:
        name = thread_contact_name if is_valid_contact_name(thread_contact_name) else phone_to_name.get(thread_key)
        if name:
            return (name, thread_key)
        return (thread_key, thread_key)

    participants = thread_key.split("~")
    resolved = [phone_to_name.get(p, p) for p in participants]
    if is_valid_contact_name(thread_contact_name) and "(Unknown)" not in (thread_contact_name or ""):
        title = (thread_contact_name or "").strip()
    elif len(resolved) <= 3:
        title = ", ".join(resolved)
    else:
        title = f"{', '.join(resolved[:3])} +{len(resolved) - 3} others"

    subtitle = ", ".join(
        f"{phone_to_name[p]} ({p})" if p in phone_to_name else p for p in participants
    )
    return (title, subtitle)


def _render_attachment_html(att: dict) -> str:
    fname = att["filename"]
    href = f"../media/{quote(fname)}"
    ct_type = att.get("ct_type", "")
    orig = html.escape(att.get("original_name") or fname)
    size_str = format_bytes(int(att.get("size_bytes", 0)))

    if ct_type == "image":
        return (
            f'<div class="att att-image">'
            f'<a href="{href}" target="_blank" rel="noopener">'
            f'<img src="{href}" alt="{orig}" loading="lazy">'
            f"</a>"
            f'<div class="att-caption"><a href="{href}" target="_blank">{orig}</a> ({size_str})</div>'
            f"</div>"
        )
    if ct_type == "video":
        return (
            f'<div class="att att-video">'
            f'<video controls preload="metadata" src="{href}"></video>'
            f'<div class="att-caption"><a href="{href}" target="_blank">{orig}</a> ({size_str})</div>'
            f"</div>"
        )
    if ct_type == "audio":
        return (
            f'<div class="att att-audio">'
            f'<audio controls preload="none" src="{href}"></audio>'
            f'<div class="att-caption"><a href="{href}" target="_blank">{orig}</a> ({size_str})</div>'
            f"</div>"
        )
    return (
        f'<div class="att att-file">'
        f'<a href="{href}" target="_blank" rel="noopener">📎 {orig}</a> '
        f'<span class="att-size">({size_str})</span>'
        f"</div>"
    )


def _render_attachment_md(att: dict) -> str:
    fname = att["filename"]
    rel_path = f"../media/{quote(fname)}"
    orig = (att.get("original_name") or fname).replace("[", "\\[").replace("]", "\\]")
    size_str = format_bytes(int(att.get("size_bytes", 0)))
    if att.get("ct_type") == "image":
        return f"![{orig}]({rel_path})"
    return f"[{orig} ({size_str})]({rel_path})"


THREAD_HTML_CSS = """
:root {
  --bg: #f6f7f9;
  --card: #ffffff;
  --text: #1a1d21;
  --muted: #656d76;
  --border: #dfe3e8;
  --sent-bg: #1a73e8;
  --sent-text: #ffffff;
  --recv-bg: #ffffff;
  --recv-text: #1a1d21;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.45;
}
header {
  position: sticky;
  top: 0;
  z-index: 10;
  background: var(--card);
  border-bottom: 1px solid var(--border);
  padding: 12px 20px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
header .back {
  color: #1a73e8;
  text-decoration: none;
  font-weight: 600;
  margin-right: 12px;
}
header h1 {
  margin: 0;
  font-size: 1.15rem;
}
header .meta {
  font-size: 0.85rem;
  color: var(--muted);
}
#search {
  padding: 6px 12px;
  border: 1px solid var(--border);
  border-radius: 18px;
  font-size: 0.9rem;
  min-width: 220px;
}
main {
  max-width: 860px;
  margin: 18px auto 48px;
  padding: 0 16px;
}
.day-sep {
  text-align: center;
  margin: 22px 0 12px;
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--muted);
}
.day-sep span {
  background: #e6eaef;
  padding: 3px 12px;
  border-radius: 12px;
}
.msg-row {
  display: flex;
  flex-direction: column;
  margin-bottom: 10px;
}
.msg-row.sent { align-items: flex-end; }
.msg-row.received { align-items: flex-start; }
.msg-row.other { align-items: flex-start; }
.sender {
  font-size: 0.78rem;
  color: var(--muted);
  margin: 0 8px 3px;
}
.bubble {
  max-width: 78%;
  padding: 10px 14px;
  border-radius: 16px;
  border: 1px solid var(--border);
  background: var(--recv-bg);
  color: var(--recv-text);
  word-wrap: break-word;
  overflow-wrap: anywhere;
}
.msg-row.sent .bubble {
  background: var(--sent-bg);
  color: var(--sent-text);
  border-color: transparent;
}
.msg-row.sent .bubble a { color: #dbeafe; }
.subject {
  font-weight: 600;
  margin-bottom: 4px;
  font-size: 0.92rem;
}
.body { white-space: pre-wrap; }
.time {
  font-size: 0.72rem;
  color: var(--muted);
  margin: 3px 8px 0;
}
.att { margin-top: 8px; }
.att-image img {
  max-width: 100%;
  max-height: 420px;
  border-radius: 10px;
  display: block;
}
.att-video video {
  max-width: 100%;
  max-height: 360px;
  border-radius: 10px;
  display: block;
}
.att-audio audio { max-width: 100%; }
.att-caption {
  font-size: 0.75rem;
  margin-top: 4px;
  opacity: 0.85;
}
.att-file {
  padding: 6px 10px;
  border-radius: 8px;
  background: rgba(0, 0, 0, 0.06);
}
.msg-row.sent .att-file { background: rgba(255, 255, 255, 0.16); }
.hidden { display: none !important; }
"""


def _write_conversation_files(
    conn: sqlite3.Connection,
    output_dir: str,
    phone_to_name: Dict[str, str],
    output_format: str,
    stats: ExtractionStats,
) -> List[dict]:
    write_html = output_format in ("html", "both")
    write_md = output_format in ("md", "both")

    conv_html_dir = os.path.join(output_dir, "conversations")
    conv_md_dir = os.path.join(output_dir, "conversations_md")
    if write_html:
        os.makedirs(conv_html_dir, exist_ok=True)
    if write_md:
        os.makedirs(conv_md_dir, exist_ok=True)

    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            m.thread_key,
            MAX(m.is_group) AS is_group,
            COUNT(*) AS msg_count,
            MIN(m.timestamp_ms) AS first_ts,
            MAX(m.timestamp_ms) AS last_ts,
            tn.contact_name
        FROM messages m
        LEFT JOIN thread_names tn ON tn.thread_key = m.thread_key
        GROUP BY m.thread_key
        ORDER BY last_ts DESC, msg_count DESC
        """
    )
    threads = cur.fetchall()
    used_stems: Set[str] = set()
    index_entries: List[dict] = []

    for thread_key, is_group_int, msg_count, first_ts, last_ts, thread_contact_name in threads:
        observed_senders: List[str] = []
        if thread_key.endswith("@rcs.google.com") or not is_group_int:
            sender_cur = conn.cursor()
            sender_cur.execute(
                """
                SELECT DISTINCT sender_address
                FROM messages
                WHERE thread_key = ? AND sender_address IS NOT NULL AND sender_address NOT IN ('me', 'unknown')
                ORDER BY sender_address ASC
                """,
                (thread_key,),
            )
            observed_senders = [row[0] for row in sender_cur.fetchall()]

        is_group = bool(is_group_int) or thread_key.endswith("@rcs.google.com") or len(observed_senders) > 1
        display_title, subtitle = _resolve_display_title(
            thread_key,
            is_group,
            thread_contact_name,
            phone_to_name,
            observed_senders=observed_senders,
        )
        stem = _make_thread_filename(thread_key, display_title, used_stems, is_group=is_group)
        html_rel = f"conversations/{stem}.html" if write_html else None
        md_rel = f"conversations_md/{stem}.md" if write_md else None

        _, first_str, _ = format_timestamp_ms(first_ts)
        _, last_str, _ = format_timestamp_ms(last_ts)

        msg_cur = conn.cursor()
        msg_cur.execute(
            """
            SELECT timestamp_ms, readable_date, kind, direction, sender_address, subject, body, attachments_json
            FROM messages
            WHERE thread_key = ?
            ORDER BY timestamp_ms ASC, id ASC
            """,
            (thread_key,),
        )

        media_count = 0
        html_f = open(os.path.join(output_dir, "conversations", f"{stem}.html"), "w", encoding="utf-8") if html_rel else None
        md_f = open(os.path.join(output_dir, "conversations_md", f"{stem}.md"), "w", encoding="utf-8") if md_rel else None

        try:
            if html_f:
                html_f.write(
                    f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(display_title)} — SMS Conversation</title>
<style>{THREAD_HTML_CSS}</style>
</head>
<body>
<header>
  <div>
    <a class="back" href="../index.html">&larr; All Conversations</a>
    <span style="font-weight:700;font-size:1.1rem;">{html.escape(display_title)}</span>
    <div class="meta">{html.escape(subtitle)} &middot; {msg_count:,} messages &middot; {html.escape(first_str)} to {html.escape(last_str)}</div>
  </div>
  <input id="search" type="search" placeholder="Search messages in thread..." aria-label="Search messages">
</header>
<main id="messages">
"""
                )

            if md_f:
                md_f.write(f"# {display_title}\n\n")
                md_f.write(f"- **Participants**: {subtitle}\n")
                md_f.write(f"- **Messages**: {msg_count:,}\n")
                md_f.write(f"- **Date Range**: {first_str} to {last_str}\n\n---\n")

            current_day = None
            for (
                ts_ms,
                readable_date,
                kind,
                direction,
                sender_address,
                subject,
                body,
                attachments_json,
            ) in msg_cur:
                day_heading, time_str, _ = format_timestamp_ms(ts_ms, readable_date or "")
                attachments = json.loads(attachments_json) if attachments_json else []
                media_count += len(attachments)

                # Resolve sender label
                if direction == "sent":
                    sender_label = "Me"
                elif sender_address and sender_address != "unknown":
                    s_name = phone_to_name.get(sender_address)
                    sender_label = f"{s_name} ({sender_address})" if s_name else sender_address
                else:
                    sender_label = display_title if not is_group else "Unknown"

                row_class = "sent" if direction == "sent" else ("received" if direction == "received" else "other")

                if day_heading != current_day:
                    current_day = day_heading
                    if html_f:
                        html_f.write(f'<div class="day-sep"><span>{html.escape(day_heading)}</span></div>\n')
                    if md_f:
                        md_f.write(f"\n## {day_heading}\n\n")

                if html_f:
                    html_f.write(f'<div class="msg-row {row_class}">\n')
                    if is_group or direction not in ("sent", "received"):
                        html_f.write(f'  <div class="sender">{html.escape(sender_label)}</div>\n')
                    html_f.write('  <div class="bubble">\n')
                    if subject:
                        html_f.write(f'    <div class="subject">Subject: {html.escape(subject)}</div>\n')
                    if body:
                        html_f.write(f'    <div class="body">{html.escape(body)}</div>\n')
                    for att in attachments:
                        html_f.write("    " + _render_attachment_html(att) + "\n")
                    if not body and not subject and not attachments:
                        html_f.write('    <div class="body" style="opacity:0.6;">(empty message)</div>\n')
                    html_f.write("  </div>\n")
                    kind_badge = f" · {kind.upper()}" if kind == "mms" else ""
                    html_f.write(f'  <div class="time">{html.escape(time_str)}{kind_badge}</div>\n')
                    html_f.write("</div>\n")

                if md_f:
                    kind_tag = " *(MMS)*" if kind == "mms" else ""
                    md_f.write(f"**{sender_label}** — `{time_str}`{kind_tag}\n\n")
                    if subject:
                        md_f.write(f"*Subject: {subject}*\n\n")
                    if body:
                        md_f.write(f"{body}\n\n")
                    for att in attachments:
                        md_f.write(_render_attachment_md(att) + "\n\n")
                    if not body and not subject and not attachments:
                        md_f.write("*(empty message)*\n\n")

            if html_f:
                html_f.write(
                    """</main>
<script>
const input = document.getElementById('search');
input.addEventListener('input', () => {
  const q = input.value.trim().toLowerCase();
  document.querySelectorAll('.msg-row').forEach(el => {
    el.classList.toggle('hidden', q !== '' && !el.textContent.toLowerCase().includes(q));
  });
});
</script>
</body>
</html>
"""
                )
        finally:
            if html_f:
                html_f.close()
            if md_f:
                md_f.close()

        index_entries.append(
            {
                "thread_key": thread_key,
                "title": display_title,
                "subtitle": subtitle,
                "is_group": is_group,
                "msg_count": msg_count,
                "media_count": media_count,
                "first_ts": first_ts,
                "last_ts": last_ts,
                "first_str": first_str,
                "last_str": last_str,
                "html_rel": html_rel,
                "md_rel": md_rel,
            }
        )

    stats.conversations_count = len(index_entries)
    return index_entries


def _write_index_html(output_dir: str, index_entries: List[dict], stats: ExtractionStats) -> None:
    rows_html = []
    for entry in index_entries:
        title_esc = html.escape(entry["title"])
        sub_esc = html.escape(entry["subtitle"])
        group_badge = '<span class="badge">Group</span>' if entry["is_group"] else ""
        links = []
        if entry["html_rel"]:
            links.append(f'<a href="{quote(entry["html_rel"])}">HTML</a>')
        if entry["md_rel"]:
            links.append(f'<a href="{quote(entry["md_rel"])}">Markdown</a>')
        main_href = quote(entry["html_rel"] or entry["md_rel"] or "#")

        rows_html.append(
            f'<tr data-search="{html.escape((entry["title"] + " " + entry["subtitle"]).lower())}" '
            f'data-msgs="{entry["msg_count"]}" data-last="{entry["last_ts"]}" data-media="{entry["media_count"]}">'
            f'<td><a class="thread-link" href="{main_href}">{title_esc}</a> {group_badge}'
            f'<div class="sub">{sub_esc}</div></td>'
            f'<td class="num">{entry["msg_count"]:,}</td>'
            f'<td class="num">{entry["media_count"]:,}</td>'
            f'<td class="dates">{html.escape(entry["first_str"][:10])} &rarr; {html.escape(entry["last_str"][:10])}</td>'
            f'<td class="links">{" &middot; ".join(links)}</td>'
            f"</tr>"
        )

    cat_summary = ", ".join(
        f"{count:,} {cat}" for cat, count in sorted(stats.media_by_category.items())
    ) or "0 files"

    index_path = os.path.join(output_dir, "index.html")
    with open(index_path, "w", encoding="utf-8") as f:
        f.write(
            f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Android Messages Backup Archive</title>
<style>
body {{
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  background: #f6f7f9;
  color: #1a1d21;
}}
.wrap {{ max-width: 1080px; margin: 28px auto; padding: 0 20px; }}
h1 {{ margin: 0 0 8px; }}
.stats {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px;
  margin: 18px 0 22px;
}}
.stat-card {{
  background: #fff;
  border: 1px solid #dfe3e8;
  border-radius: 10px;
  padding: 14px 16px;
}}
.stat-card .val {{ font-size: 1.5rem; font-weight: 700; }}
.stat-card .lbl {{ font-size: 0.82rem; color: #656d76; margin-top: 2px; }}
.controls {{
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 14px;
}}
#filter {{
  flex: 1;
  min-width: 240px;
  padding: 9px 14px;
  border: 1px solid #dfe3e8;
  border-radius: 8px;
  font-size: 0.95rem;
}}
#sort {{
  padding: 9px 12px;
  border: 1px solid #dfe3e8;
  border-radius: 8px;
  background: #fff;
  font-size: 0.92rem;
}}
table {{
  width: 100%;
  border-collapse: collapse;
  background: #fff;
  border: 1px solid #dfe3e8;
  border-radius: 10px;
  overflow: hidden;
}}
th, td {{
  padding: 11px 14px;
  border-bottom: 1px solid #eef0f3;
  text-align: left;
}}
th {{ background: #fafbfc; font-size: 0.82rem; text-transform: uppercase; color: #656d76; }}
.thread-link {{ color: #1a73e8; text-decoration: none; font-weight: 600; }}
.thread-link:hover {{ text-decoration: underline; }}
.sub {{ font-size: 0.8rem; color: #656d76; margin-top: 2px; word-break: break-all; }}
.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
.dates, .links {{ white-space: nowrap; font-size: 0.86rem; }}
.links a {{ color: #1a73e8; text-decoration: none; }}
.badge {{
  display: inline-block;
  font-size: 0.72rem;
  background: #e8f0fe;
  color: #1967d2;
  padding: 1px 7px;
  border-radius: 10px;
  margin-left: 6px;
  vertical-align: middle;
}}
.hidden {{ display: none; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Android Messages Backup Archive</h1>
  <div class="stats">
    <div class="stat-card"><div class="val">{stats.conversations_count:,}</div><div class="lbl">Conversations</div></div>
    <div class="stat-card"><div class="val">{stats.sms_count + stats.mms_count:,}</div><div class="lbl">Messages ({stats.sms_count:,} SMS / {stats.mms_count:,} MMS)</div></div>
    <div class="stat-card"><div class="val">{stats.media_unique_saved:,}</div><div class="lbl">Unique Media ({html.escape(cat_summary)})</div></div>
    <div class="stat-card"><div class="val">{stats.media_duplicates_reused:,}</div><div class="lbl">Duplicate Media Deduplicated</div></div>
  </div>
  <div class="controls">
    <input id="filter" type="search" placeholder="Filter conversations by contact name or phone number...">
    <select id="sort">
      <option value="last">Sort: Most Recent</option>
      <option value="msgs">Sort: Most Messages</option>
      <option value="media">Sort: Most Media</option>
      <option value="name">Sort: Name (A-Z)</option>
    </select>
  </div>
  <table>
    <thead>
      <tr>
        <th>Conversation</th>
        <th class="num">Messages</th>
        <th class="num">Media</th>
        <th>Date Range</th>
        <th>View</th>
      </tr>
    </thead>
    <tbody id="tbody">
      {"".join(rows_html)}
    </tbody>
  </table>
</div>
<script>
const filterInput = document.getElementById('filter');
const sortSelect = document.getElementById('sort');
const tbody = document.getElementById('tbody');

filterInput.addEventListener('input', () => {{
  const q = filterInput.value.trim().toLowerCase();
  tbody.querySelectorAll('tr').forEach(tr => {{
    tr.classList.toggle('hidden', q !== '' && !tr.dataset.search.includes(q));
  }});
}});

sortSelect.addEventListener('change', () => {{
  const mode = sortSelect.value;
  const rows = Array.from(tbody.querySelectorAll('tr'));
  rows.sort((a, b) => {{
    if (mode === 'msgs') return Number(b.dataset.msgs) - Number(a.dataset.msgs);
    if (mode === 'media') return Number(b.dataset.media) - Number(a.dataset.media);
    if (mode === 'name') return a.dataset.search.localeCompare(b.dataset.search);
    return Number(b.dataset.last) - Number(a.dataset.last);
  }});
  rows.forEach(r => tbody.appendChild(r));
}});
</script>
</body>
</html>
"""
        )


def extract_conversations_and_media(
    input_path: str,
    output_dir: str,
    process_image: bool = True,
    process_video: bool = True,
    process_audio: bool = True,
    process_pdf: bool = True,
    output_format: str = "both",
    overwrite: bool = False,
    progress_every: int = 25000,
) -> ExtractionStats:
    """
    Stream SMS Backup & Restore XML file(s) in constant memory, extracting all
    selected MMS media into <output_dir>/media/ (with on-the-fly MD5 deduplication)
    and generating per-conversation HTML/Markdown files linked to the extracted media.
    """
    if output_format not in ("html", "md", "both", "none"):
        raise ValueError(f"Unsupported output_format: {output_format}")

    if os.path.exists(output_dir):
        if not os.path.isdir(output_dir):
            raise ValueError(f"Output path exists and is not a directory: {output_dir}")
        with os.scandir(output_dir) as entries:
            if any(entries) and not overwrite:
                raise FileExistsError(
                    f"Output directory is not empty: {output_dir}. Pass --overwrite to reuse it."
                )
    else:
        os.makedirs(output_dir, exist_ok=True)

    media_dir = os.path.join(output_dir, "media")
    os.makedirs(media_dir, exist_ok=True)

    xml_files = _collect_xml_files(input_path)
    if not xml_files:
        raise FileNotFoundError(f"No XML files found in: {input_path}")

    stats = ExtractionStats()
    start_time = time.time()
    hash_to_filename: Dict[str, str] = {}
    phone_to_name: Dict[str, str] = {}

    tmp_db_fd, tmp_db_path = tempfile.mkstemp(prefix="sms_extract_", suffix=".sqlite", dir=output_dir)
    os.close(tmp_db_fd)
    conn = _init_db(tmp_db_path)

    pending_rows: List[tuple] = []
    BATCH_SIZE = 5000

    def flush_batch() -> None:
        if not pending_rows:
            return
        before = conn.total_changes
        conn.executemany(
            """
            INSERT OR IGNORE INTO messages (
                thread_key, is_group, timestamp_ms, readable_date,
                kind, direction, sender_address, contact_name,
                subject, body, attachments_json, dedup_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            pending_rows,
        )
        inserted = conn.total_changes - before
        stats.duplicate_messages_skipped += len(pending_rows) - inserted
        pending_rows.clear()

    try:
        for file_path in xml_files:
            stats.xml_files_processed += 1
            file_size_mb = os.path.getsize(file_path) / (1024 * 1024)
            print(
                f"Streaming {os.path.basename(file_path)} ({file_size_mb:.1f} MB)...",
                flush=True,
            )

            # Track active <mms> state so <part> elements can be decoded and freed immediately
            in_mms = False
            mms_meta: dict = {}
            mms_texts: List[str] = []
            mms_attachments: List[dict] = []
            mms_from_addrs: List[str] = []
            mms_all_addrs: List[str] = []

            context = lxml.etree.iterparse(
                file_path,
                events=("start", "end"),
                huge_tree=True,
                recover=True,
            )

            for event, elem in context:
                tag = elem.tag

                if event == "start":
                    if tag == "mms":
                        in_mms = True
                        mms_meta = {
                            "date_ms": parse_epoch_ms(elem.get("date")),
                            "readable_date": elem.get("readable_date", ""),
                            "address": elem.get("address", ""),
                            "contact_name": elem.get("contact_name", ""),
                            "msg_box": elem.get("msg_box", ""),
                            "m_type": elem.get("m_type", ""),
                            "sub": elem.get("sub", ""),
                        }
                        mms_texts = []
                        mms_attachments = []
                        mms_from_addrs = []
                        mms_all_addrs = []
                    continue

                # event == "end"
                if tag == "sms":
                    ts_ms = parse_epoch_ms(elem.get("date"))
                    readable_date = elem.get("readable_date", "")
                    raw_addr = elem.get("address", "")
                    contact_name = elem.get("contact_name", "")
                    sms_type = elem.get("type", "")
                    direction = SMS_TYPE_LABELS.get(sms_type, "other")
                    subject = clean_utf8(elem.get("subject", ""))
                    if subject == "null":
                        subject = ""
                    body = clean_utf8(elem.get("body", "") or "")

                    thread_key, participants, is_group = normalize_thread_key(raw_addr)
                    if not is_group and is_valid_contact_name(contact_name):
                        phone_to_name[thread_key] = contact_name.strip()

                    sender_addr = "me" if direction == "sent" else thread_key
                    dedup_key = hashlib.md5(
                        f"sms|{thread_key}|{ts_ms}|{direction}|{body}".encode("utf-8", errors="replace")
                    ).hexdigest()

                    pending_rows.append(
                        (
                            thread_key,
                            0,
                            ts_ms,
                            readable_date,
                            "sms",
                            direction,
                            sender_addr,
                            contact_name if is_valid_contact_name(contact_name) else None,
                            subject,
                            body,
                            "[]",
                            dedup_key,
                        )
                    )
                    stats.sms_count += 1
                    if len(pending_rows) >= BATCH_SIZE:
                        flush_batch()
                    if (stats.sms_count + stats.mms_count) % progress_every == 0:
                        print(
                            f"  Progress: {stats.sms_count:,} SMS, {stats.mms_count:,} MMS, "
                            f"{stats.media_unique_saved:,} unique media saved...",
                            flush=True,
                        )
                    _clear_element(elem)

                elif tag == "part" and in_mms:
                    ct_raw = (elem.get("ct") or "").strip().lower()
                    # Strip any MIME parameters like "; charset=utf-8"
                    ct_value = ct_raw.split(";", 1)[0].strip()
                    ct_type, _, ct_subtype = ct_value.partition("/")

                    if ct_value == "text/plain":
                        part_text = elem.get("text")
                        if part_text and part_text != "null":
                            mms_texts.append(part_text)
                        else:
                            data_b64 = elem.get("data")
                            if data_b64:
                                try:
                                    decoded = base64.b64decode(data_b64).decode("utf-8", errors="replace")
                                    if decoded:
                                        mms_texts.append(decoded)
                                except (binascii.Error, ValueError):
                                    pass
                    elif ct_value == "application/smil":
                        pass  # SMIL layout metadata, skip
                    elif is_supported_media(
                        ct_type,
                        ct_subtype,
                        process_image,
                        process_video,
                        process_audio,
                        process_pdf,
                    ):
                        att = _save_media_part(
                            data_b64=elem.get("data") or "",
                            ct_type=ct_type,
                            ct_subtype=ct_subtype,
                            raw_cl=elem.get("cl") or "",
                            raw_name=elem.get("name") or "",
                            raw_fn=elem.get("fn") or "",
                            mms_date_ms=mms_meta["date_ms"],
                            mms_address=mms_meta["address"],
                            media_dir=media_dir,
                            hash_to_filename=hash_to_filename,
                            stats=stats,
                        )
                        if att is not None:
                            mms_attachments.append(att)
                    elif ct_value:
                        stats.skipped_mime_types[ct_value] += 1

                    # Free the base64 data immediately before parsing the next <part>
                    _clear_element(elem)

                elif tag == "addr" and in_mms:
                    a_val = normalize_single_address(elem.get("address") or "")
                    a_type = (elem.get("type") or "").strip()
                    if a_val != "unknown":
                        mms_all_addrs.append(a_val)
                        if a_type == "137":  # PduHeaders.FROM
                            mms_from_addrs.append(a_val)
                    _clear_element(elem)

                elif tag == "mms":
                    ts_ms = mms_meta.get("date_ms", 0)
                    readable_date = mms_meta.get("readable_date", "")
                    raw_addr = mms_meta.get("address", "")
                    contact_name = mms_meta.get("contact_name", "")
                    msg_box = mms_meta.get("msg_box", "")
                    m_type = mms_meta.get("m_type", "")
                    subject = clean_utf8(mms_meta.get("sub", ""))
                    if subject == "null":
                        subject = ""

                    direction = MMS_BOX_LABELS.get(msg_box, "")
                    if not direction:
                        if m_type == "128":
                            direction = "sent"
                        elif m_type == "132":
                            direction = "received"
                        else:
                            direction = "other"

                    # Fallback to <addrs> if <mms address=""> was missing
                    if not raw_addr and mms_all_addrs:
                        raw_addr = "~".join(dict.fromkeys(mms_all_addrs))

                    thread_key, participants, is_group = normalize_thread_key(raw_addr)
                    if not is_group and is_valid_contact_name(contact_name):
                        phone_to_name[thread_key] = contact_name.strip()
                    elif is_group and is_valid_contact_name(contact_name):
                        conn.execute(
                            "INSERT OR REPLACE INTO thread_names (thread_key, contact_name) VALUES (?, ?)",
                            (thread_key, contact_name.strip()),
                        )

                    if direction == "sent":
                        sender_addr = "me"
                    elif mms_from_addrs:
                        sender_addr = mms_from_addrs[0]
                    elif not is_group:
                        sender_addr = thread_key
                    else:
                        sender_addr = "unknown"

                    body = clean_utf8("\n".join(mms_texts))
                    att_filenames = ",".join(a["filename"] for a in mms_attachments)
                    dedup_key = hashlib.md5(
                        f"mms|{thread_key}|{ts_ms}|{direction}|{sender_addr}|{body}|{att_filenames}".encode(
                            "utf-8", errors="replace"
                        )
                    ).hexdigest()

                    pending_rows.append(
                        (
                            thread_key,
                            1 if is_group else 0,
                            ts_ms,
                            readable_date,
                            "mms",
                            direction,
                            sender_addr,
                            contact_name if is_valid_contact_name(contact_name) else None,
                            subject,
                            body,
                            json.dumps(mms_attachments, ensure_ascii=False),
                            dedup_key,
                        )
                    )
                    stats.mms_count += 1
                    in_mms = False
                    mms_meta = {}
                    mms_texts = []
                    mms_attachments = []
                    mms_from_addrs = []
                    mms_all_addrs = []

                    if len(pending_rows) >= BATCH_SIZE:
                        flush_batch()
                    if (stats.sms_count + stats.mms_count) % progress_every == 0:
                        print(
                            f"  Progress: {stats.sms_count:,} SMS, {stats.mms_count:,} MMS, "
                            f"{stats.media_unique_saved:,} unique media saved...",
                            flush=True,
                        )
                    _clear_element(elem)

                else:
                    if tag not in ("parts", "addrs", "smses"):
                        _clear_element(elem)

            del context

        flush_batch()
        conn.commit()

        # Index messages by thread and timestamp for fast per-conversation rendering
        print("Indexing messages and generating conversation files...", flush=True)
        conn.execute("CREATE INDEX idx_messages_thread_ts ON messages (thread_key, timestamp_ms, id)")
        conn.commit()

        index_entries = _write_conversation_files(
            conn=conn,
            output_dir=output_dir,
            phone_to_name=phone_to_name,
            output_format=output_format,
            stats=stats,
        )

        if output_format in ("html", "both"):
            _write_index_html(output_dir, index_entries, stats)

    finally:
        conn.close()
        if os.path.exists(tmp_db_path):
            os.remove(tmp_db_path)

    stats.elapsed_seconds = time.time() - start_time
    summary_path = os.path.join(output_dir, "summary.json")
    with open(summary_path, "w", encoding="utf-8") as sf:
        json.dump(stats.to_dict(), sf, indent=2)

    print(
        f"Done in {stats.elapsed_seconds:.2f}s: "
        f"{stats.conversations_count:,} conversations, "
        f"{stats.sms_count:,} SMS, {stats.mms_count:,} MMS, "
        f"{stats.media_unique_saved:,} unique media files saved "
        f"({stats.media_duplicates_reused:,} duplicates deduplicated, {stats.media_errors:,} errors).",
        flush=True,
    )
    return stats
