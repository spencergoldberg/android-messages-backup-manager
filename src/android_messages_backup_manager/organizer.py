"""
Organize extracted SMS/MMS media into Google Photos-ready categories,
losslessly preserve original EXIF/GPS metadata, stamp missing EXIF timestamps
from MMS message dates, generate browser-friendly HEIC previews, optionally
classify photos with YOLOv8n (People & Pets vs Other Photos), and enrich
messages.sqlite + static HTML/Markdown links.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

try:
    import piexif
except ImportError:
    piexif = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = None  # Allow high-MP panoramas without DecompressionBombWarning
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HAS_HEIF = True
except ImportError:
    HAS_HEIF = False

UTC_TZ = datetime.timezone.utc

CAT_PEOPLE_PETS = "1_People_and_Pets"
CAT_OTHER_PHOTOS = "2_Other_Photos"
CAT_SCREENSHOTS = "3_Screenshots_and_Documents"
CAT_GIFS_STICKERS = "4_GIFs_Stickers_and_Memes"
CAT_VIDEOS = "5_Videos"
CAT_AUDIO = "6_Audio"
CAT_PDFS = "7_PDFs"

ALL_CATEGORIES = [
    CAT_PEOPLE_PETS,
    CAT_OTHER_PHOTOS,
    CAT_SCREENSHOTS,
    CAT_GIFS_STICKERS,
    CAT_VIDEOS,
    CAT_AUDIO,
    CAT_PDFS,
]

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".avif", ".tiff"}
VIDEO_EXTS = {".mp4", ".3gp", ".3gpp", ".3gp63_", ".mov", ".avi", ".webm", ".mkv", ".m4v"}
AUDIO_EXTS = {".amr", ".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac", ".flac", ".qcp", ".awb"}

# COCO class IDs for People & Pets
PEOPLE_CLASS_ID = 0
PET_CLASS_IDS = {14, 15, 16, 17, 18, 19, 21}  # bird, cat, dog, horse, sheep, cow, bear
PERSON_CONF = 0.32
PET_CONF = 0.25


def resolve_timezone(tz_name: Optional[str] = None) -> datetime.tzinfo:
    """Resolve an IANA timezone name or 'local' into a tzinfo object."""
    if not tz_name or tz_name.strip().lower() == "local":
        local_tz = datetime.datetime.now().astimezone().tzinfo
        return local_tz if local_tz is not None else UTC_TZ
    return ZoneInfo(tz_name.strip())


def parse_utc_to_local(ts_str: str, local_tz: datetime.tzinfo) -> Optional[datetime.datetime]:
    if not ts_str or ts_str.startswith("0000"):
        return None
    try:
        dt_utc = datetime.datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC_TZ)
        return dt_utc.astimezone(local_tz)
    except ValueError:
        return None


def parse_exif_dt(raw: Optional[str], local_tz: datetime.tzinfo) -> Optional[datetime.datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.startswith("0000"):
        return None
    m = re.match(r"^(\d{4}):(\d{2}):(\d{2})\s+(\d{2}):(\d{2}):(\d{2})", s)
    if not m:
        return None
    try:
        y, mo, d, hh, mm, ss = map(int, m.groups())
        if y < 1995 or y > 2035:
            return None
        return datetime.datetime(y, mo, d, hh, mm, ss, tzinfo=local_tz)
    except ValueError:
        return None


def format_exif_offset(dt: datetime.datetime) -> str:
    off = dt.utcoffset()
    if off is None:
        return "+00:00"
    total_min = int(off.total_seconds() // 60)
    sign = "+" if total_min >= 0 else "-"
    total_min = abs(total_min)
    return f"{sign}{total_min // 60:02d}:{total_min % 60:02d}"


def _dms_to_decimal(dms, ref: str) -> Optional[float]:
    try:
        vals = []
        for item in dms:
            if isinstance(item, tuple) and len(item) == 2:
                num, den = item
                vals.append(float(num) / float(den) if den else 0.0)
            else:
                vals.append(float(item))
        if len(vals) != 3:
            return None
        dec = vals[0] + vals[1] / 60.0 + vals[2] / 3600.0
        if ref.upper() in ("S", "W"):
            dec = -dec
        return dec
    except Exception:
        return None


def _python_exif_audit(media_dir: str) -> Dict[str, dict]:
    """Pure-Python EXIF/dimension audit fallback when exiftool is not installed."""
    out: Dict[str, dict] = {}
    if not os.path.isdir(media_dir):
        return out
    for fn in sorted(os.listdir(media_dir)):
        path = os.path.join(media_dir, fn)
        if not os.path.isfile(path):
            continue
        ext = os.path.splitext(fn)[1].lower()
        rec: dict = {"FileName": fn}
        if Image is not None and ext in IMAGE_EXTS:
            try:
                with Image.open(path) as im:
                    rec["ImageWidth"], rec["ImageHeight"] = im.size
            except Exception:
                pass
        if piexif is not None and ext in (".jpg", ".jpeg"):
            try:
                exif_dict = piexif.load(path)
                zeroth = exif_dict.get("0th", {})
                exif_ifd = exif_dict.get("Exif", {})
                gps_ifd = exif_dict.get("GPS", {})

                def _dec(val) -> str:
                    if isinstance(val, bytes):
                        return val.decode("utf-8", errors="ignore").strip("\x00 ")
                    return str(val).strip()

                if piexif.ExifIFD.DateTimeOriginal in exif_ifd:
                    rec["DateTimeOriginal"] = _dec(exif_ifd[piexif.ExifIFD.DateTimeOriginal])
                if piexif.ExifIFD.DateTimeDigitized in exif_ifd:
                    rec["CreateDate"] = _dec(exif_ifd[piexif.ExifIFD.DateTimeDigitized])
                if piexif.ImageIFD.Make in zeroth:
                    rec["Make"] = _dec(zeroth[piexif.ImageIFD.Make])
                if piexif.ImageIFD.Model in zeroth:
                    rec["Model"] = _dec(zeroth[piexif.ImageIFD.Model])

                lat_dms = gps_ifd.get(piexif.GPSIFD.GPSLatitude)
                lat_ref = gps_ifd.get(piexif.GPSIFD.GPSLatitudeRef, b"N")
                lon_dms = gps_ifd.get(piexif.GPSIFD.GPSLongitude)
                lon_ref = gps_ifd.get(piexif.GPSIFD.GPSLongitudeRef, b"E")
                if lat_dms and lon_dms:
                    lat = _dms_to_decimal(lat_dms, _dec(lat_ref))
                    lon = _dms_to_decimal(lon_dms, _dec(lon_ref))
                    if lat is not None and lon is not None:
                        rec["GPSLatitude"] = lat
                        rec["GPSLongitude"] = lon
            except Exception:
                pass
        out[fn] = rec
    return out


def run_exif_audit(media_dir: str) -> Dict[str, dict]:
    """Audit media metadata using exiftool if available, otherwise pure-Python Pillow/piexif."""
    exiftool_bin = shutil.which("exiftool")
    if exiftool_bin:
        print("Running exiftool batch metadata audit...", flush=True)
        cmd = [
            exiftool_bin,
            "-j",
            "-n",
            "-q",
            "-charset",
            "filename=utf8",
            "-FileName",
            "-DateTimeOriginal",
            "-CreateDate",
            "-MediaCreateDate",
            "-GPSLatitude",
            "-GPSLongitude",
            "-Make",
            "-Model",
            "-ImageWidth",
            "-ImageHeight",
            media_dir,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.stdout.strip():
            records = json.loads(res.stdout)
            out: Dict[str, dict] = {}
            for rec in records:
                fn = rec.get("FileName")
                if fn:
                    out[fn] = rec
            print(f"Audited metadata for {len(out):,} media files via exiftool.", flush=True)
            return out

    print("exiftool not found; using built-in Python EXIF/image metadata reader.", flush=True)
    out = _python_exif_audit(media_dir)
    print(f"Audited metadata for {len(out):,} media files.", flush=True)
    return out


def has_meaningful_transparency(img) -> bool:
    if img.mode not in ("RGBA", "LA", "PA"):
        return False
    alpha = img.getchannel("A")
    small = alpha.resize((64, 64))
    data = list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())
    transparent = sum(1 for a in data if a < 128)
    return (transparent / len(data)) >= 0.12


def is_phone_screenshot_heuristic(fn: str, ext: str, w: int, h: int, exif_rec: dict) -> bool:
    lower = fn.lower()
    if "screenshot" in lower or "screensho" in lower or "screen_shot" in lower:
        return True
    has_camera = bool(exif_rec.get("Make") or exif_rec.get("Model"))
    if has_camera:
        return False
    # PNG without camera EXIF and typical phone screen dimensions/aspect ratio
    if ext == ".png" and w > 0 and h > 0:
        ratio = max(w, h) / max(1, min(w, h))
        if ratio >= 1.75 and min(w, h) >= 320:
            return True
    return False


def stamp_jpeg_exif_lossless(path: str, dt: datetime.datetime) -> bool:
    """Losslessly inject DateTimeOriginal/Digitized/ModifyDate into JPEG EXIF without touching GPS/pixels."""
    if piexif is None:
        return False
    dt_bytes = dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii")
    off_bytes = format_exif_offset(dt).encode("ascii")
    try:
        exif_dict = piexif.load(path)
    except Exception:
        exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}

    exif_dict.setdefault("0th", {})
    exif_dict.setdefault("Exif", {})
    exif_dict["0th"].setdefault(piexif.ImageIFD.DateTime, dt_bytes)
    exif_dict["Exif"][piexif.ExifIFD.DateTimeOriginal] = dt_bytes
    exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = dt_bytes
    # OffsetTimeOriginal (0x9011) & OffsetTimeDigitized (0x9012)
    exif_dict["Exif"][0x9011] = off_bytes
    exif_dict["Exif"][0x9012] = off_bytes

    try:
        exif_bytes = piexif.dump(exif_dict)
        piexif.insert(exif_bytes, path)
        return True
    except Exception:
        try:
            exif_dict["thumbnail"] = None
            exif_dict["1st"] = {}
            exif_bytes = piexif.dump(exif_dict)
            piexif.insert(exif_bytes, path)
            return True
        except Exception:
            return False


def _run_yolo_classification(
    src_media: str,
    yolo_candidates: List[str],
    categories: Dict[str, str],
    detected_labels: Dict[str, List[str]],
    yolo_cache: Dict[str, dict],
    yolo_cache_path: Optional[str],
    yolo_model_path: Optional[str] = None,
) -> None:
    """Classify candidate photos into People & Pets vs Other Photos using YOLOv8n."""
    if not yolo_candidates:
        return

    try:
        from ultralytics import YOLO
    except ImportError:
        print(
            "Note: 'ultralytics' is not installed; skipping AI People & Pets detection.\n"
            "  Install with: pip install 'android-messages-backup-manager[ai]'\n"
            "  Placing remaining camera photos into 2_Other_Photos.",
            flush=True,
        )
        for fn in yolo_candidates:
            categories[fn] = CAT_OTHER_PHOTOS
            detected_labels[fn] = []
        return

    if Image is None or ImageOps is None:
        for fn in yolo_candidates:
            categories[fn] = CAT_OTHER_PHOTOS
            detected_labels[fn] = []
        return

    try:
        import torch

        torch.set_num_threads(2)
    except Exception:
        pass

    model_target = yolo_model_path or "yolov8n.pt"
    use_onnx = model_target.lower().endswith(".onnx") and os.path.isfile(model_target)
    model = YOLO(model_target, task="detect") if use_onnx else YOLO(model_target)
    class_names = model.names
    print(f"Using {'ONNX' if use_onnx else 'PyTorch'} YOLO model ({model_target}) @ imgsz=320", flush=True)

    def _load_thumb(fn: str):
        p = os.path.join(src_media, fn)
        try:
            with Image.open(p) as im:
                if im.format == "JPEG":
                    im.draft("RGB", (480, 480))
                im_rgb = ImageOps.exif_transpose(im).convert("RGB")
                im_rgb.thumbnail((480, 480))
                return (fn, im_rgb)
        except Exception:
            return (fn, None)

    def _extract_result(res) -> Tuple[str, List[str]]:
        found_pp = False
        labels_set = set()
        if res.boxes is not None and len(res.boxes) > 0:
            for cid_f, conf in zip(res.boxes.cls.tolist(), res.boxes.conf.tolist()):
                cid = int(cid_f)
                cname = class_names.get(cid, str(cid))
                if cid == PEOPLE_CLASS_ID and conf >= PERSON_CONF:
                    found_pp = True
                    labels_set.add("person")
                elif cid in PET_CLASS_IDS and conf >= PET_CONF:
                    found_pp = True
                    labels_set.add(cname)
                elif conf >= 0.45:
                    labels_set.add(cname)
        return (CAT_PEOPLE_PETS if found_pp else CAT_OTHER_PHOTOS, sorted(labels_set))

    batch_size = 1 if use_onnx else 32
    chunk_size = 64
    processed = 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        for c_start in range(0, len(yolo_candidates), chunk_size):
            chunk_fns = yolo_candidates[c_start : c_start + chunk_size]
            loaded = list(pool.map(_load_thumb, chunk_fns))

            valid = [(fn, im) for fn, im in loaded if im is not None]
            for fn, im in loaded:
                if im is None:
                    categories[fn] = CAT_OTHER_PHOTOS
                    detected_labels[fn] = []
                    yolo_cache[fn] = {"cat": CAT_OTHER_PHOTOS, "labels": []}

            if use_onnx:
                for fn, im in valid:
                    res = model.predict(im, imgsz=320, conf=0.25, verbose=False)[0]
                    cat, lbls = _extract_result(res)
                    categories[fn] = cat
                    detected_labels[fn] = lbls
                    yolo_cache[fn] = {"cat": cat, "labels": lbls}
            else:
                for b_start in range(0, len(valid), batch_size):
                    sub = valid[b_start : b_start + batch_size]
                    results = model.predict(
                        [im for _, im in sub], imgsz=320, conf=0.25, verbose=False, device="cpu"
                    )
                    for (fn, _), res in zip(sub, results):
                        cat, lbls = _extract_result(res)
                        categories[fn] = cat
                        detected_labels[fn] = lbls
                        yolo_cache[fn] = {"cat": cat, "labels": lbls}

            processed += len(chunk_fns)
            if yolo_cache_path and (processed % 256 == 0 or processed == len(yolo_candidates)):
                with open(yolo_cache_path, "w", encoding="utf-8") as yf:
                    json.dump(yolo_cache, yf)
                print(
                    f"  Classified {processed:,} / {len(yolo_candidates):,} photos (checkpoint saved)...",
                    flush=True,
                )


def organize_and_tag_archive(
    extracted_dir: str,
    output_dir: str,
    timezone_name: Optional[str] = "local",
    cache_dir: Optional[str] = None,
    skip_ai: bool = False,
    enrich_exif: bool = True,
    generate_heic_previews: bool = True,
    yolo_model_path: Optional[str] = None,
    overwrite: bool = False,
) -> dict:
    """
    Build an organized, EXIF-enriched, categorized archive in `output_dir`
    from an extracted archive in `extracted_dir`.
    """
    t0 = time.time()
    local_tz = resolve_timezone(timezone_name)
    src_extracted = os.path.abspath(extracted_dir)
    dst_archive = os.path.abspath(output_dir)

    if os.path.samefile(src_extracted, dst_archive) if os.path.exists(dst_archive) else False:
        raise ValueError("Output archive directory must be different from extracted input directory.")

    src_media = os.path.join(src_extracted, "media")
    src_db = os.path.join(src_extracted, "messages.sqlite")
    if not os.path.isfile(src_db):
        raise FileNotFoundError(
            f"Missing messages.sqlite in {src_extracted}. Run `ambm build-db` first."
        )

    if os.path.exists(dst_archive):
        if not overwrite:
            with os.scandir(dst_archive) as it:
                if any(it):
                    raise FileExistsError(
                        f"Output directory is not empty: {dst_archive}. Pass --overwrite to replace it."
                    )
        shutil.rmtree(dst_archive)

    os.makedirs(dst_archive, exist_ok=True)
    dst_media_root = os.path.join(dst_archive, "media")
    for cat in ALL_CATEGORIES:
        os.makedirs(os.path.join(dst_media_root, cat), exist_ok=True)

    heic_preview_dir = os.path.join(dst_archive, ".heic_previews")
    os.makedirs(heic_preview_dir, exist_ok=True)
    if cache_dir:
        cached_heic = os.path.join(cache_dir, "heic_previews")
        if os.path.isdir(cached_heic):
            shutil.copytree(cached_heic, heic_preview_dir, dirs_exist_ok=True)

    # Load earliest MMS timestamp per filename from messages.sqlite
    conn_src = sqlite3.connect(src_db)
    file_earliest_ts: Dict[str, str] = {}
    try:
        for fn, min_ts in conn_src.execute(
            "SELECT filename, MIN(timestamp) FROM attachments GROUP BY filename"
        ):
            file_earliest_ts[fn] = min_ts
    finally:
        conn_src.close()

    exif_cache_path: Optional[str] = None
    yolo_cache_path: Optional[str] = None
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        exif_cache_path = os.path.join(cache_dir, "exif_audit.json")
        yolo_cache_path = os.path.join(cache_dir, "yolo_results.json")

    if exif_cache_path and os.path.isfile(exif_cache_path):
        print("Loading cached EXIF audit...", flush=True)
        with open(exif_cache_path, "r", encoding="utf-8") as ef:
            exif_map = json.load(ef)
    else:
        exif_map = run_exif_audit(src_media)
        if exif_cache_path:
            with open(exif_cache_path, "w", encoding="utf-8") as ef:
                json.dump(exif_map, ef)

    yolo_cache: Dict[str, dict] = {}
    if yolo_cache_path and os.path.isfile(yolo_cache_path):
        with open(yolo_cache_path, "r", encoding="utf-8") as yf:
            yolo_cache = json.load(yf)
        print(f"Loaded {len(yolo_cache):,} cached AI classifications.", flush=True)

    all_files = sorted(
        f for f in os.listdir(src_media) if os.path.isfile(os.path.join(src_media, f))
    ) if os.path.isdir(src_media) else []
    categories: Dict[str, str] = {}
    detected_labels: Dict[str, List[str]] = {}
    yolo_candidates: List[str] = []

    print(f"Pre-classifying {len(all_files):,} media files...", flush=True)
    for fn in all_files:
        ext = os.path.splitext(fn)[1].lower()
        src_path = os.path.join(src_media, fn)
        exif_rec = exif_map.get(fn, {})

        if ext == ".pdf":
            categories[fn] = CAT_PDFS
            detected_labels[fn] = ["pdf"]
            continue
        if ext in VIDEO_EXTS:
            categories[fn] = CAT_VIDEOS
            detected_labels[fn] = ["video"]
            continue
        if ext in AUDIO_EXTS:
            categories[fn] = CAT_AUDIO
            detected_labels[fn] = ["audio"]
            continue

        lower = fn.lower()
        if ext == ".gif" or "tenor" in lower or "giphy" in lower:
            categories[fn] = CAT_GIFS_STICKERS
            detected_labels[fn] = ["gif"]
            continue

        if ext in IMAGE_EXTS:
            w = int(exif_rec.get("ImageWidth") or 0)
            h = int(exif_rec.get("ImageHeight") or 0)

            if Image is not None and ImageOps is not None and ext in (".heic", ".heif"):
                prev_path = os.path.join(heic_preview_dir, os.path.splitext(fn)[0] + ".jpg")
                try:
                    with Image.open(src_path) as im:
                        w, h = im.size
                        if generate_heic_previews and not os.path.isfile(prev_path):
                            ImageOps.exif_transpose(im).convert("RGB").save(prev_path, "JPEG", quality=88)
                        if has_meaningful_transparency(im):
                            categories[fn] = CAT_GIFS_STICKERS
                            detected_labels[fn] = ["sticker"]
                            continue
                except Exception:
                    pass
            elif Image is not None and ext == ".png":
                try:
                    with Image.open(src_path) as im:
                        w, h = im.size
                        if has_meaningful_transparency(im):
                            categories[fn] = CAT_GIFS_STICKERS
                            detected_labels[fn] = ["sticker"]
                            continue
                except Exception:
                    pass

            if is_phone_screenshot_heuristic(fn, ext, w, h, exif_rec):
                categories[fn] = CAT_SCREENSHOTS
                detected_labels[fn] = ["screenshot"]
                continue

            if w > 0 and h > 0 and max(w, h) < 260 and not (exif_rec.get("Make") or exif_rec.get("Model")):
                categories[fn] = CAT_GIFS_STICKERS
                detected_labels[fn] = ["small_graphic"]
                continue

            if fn in yolo_cache:
                categories[fn] = yolo_cache[fn]["cat"]
                detected_labels[fn] = yolo_cache[fn]["labels"]
            elif skip_ai:
                categories[fn] = CAT_OTHER_PHOTOS
                detected_labels[fn] = []
            else:
                yolo_candidates.append(fn)
        else:
            categories[fn] = CAT_OTHER_PHOTOS
            detected_labels[fn] = []

    if yolo_candidates:
        print(
            f"Pre-classified/cached {len(categories):,} files; running AI detection on {len(yolo_candidates):,} photos...",
            flush=True,
        )
        _run_yolo_classification(
            src_media=src_media,
            yolo_candidates=yolo_candidates,
            categories=categories,
            detected_labels=detected_labels,
            yolo_cache=yolo_cache,
            yolo_cache_path=yolo_cache_path,
            yolo_model_path=yolo_model_path,
        )

    # 3. Copy files into categorized folders, enrich missing EXIF timestamps losslessly, and preserve mtime
    print("Copying into categorized folders & enriching EXIF timestamps...", flush=True)
    exif_stats: Counter = Counter()
    exiftool_non_jpeg_jobs: List[Tuple[str, datetime.datetime]] = []
    file_final_dt: Dict[str, datetime.datetime] = {}
    file_meta_for_db: Dict[str, dict] = {}

    for fn in all_files:
        cat = categories[fn]
        src_path = os.path.join(src_media, fn)
        dst_path = os.path.join(dst_media_root, cat, fn)
        shutil.copy2(src_path, dst_path)

        exif_rec = exif_map.get(fn, {})
        ext = os.path.splitext(fn)[1].lower()
        orig_dt = (
            parse_exif_dt(exif_rec.get("DateTimeOriginal"), local_tz)
            or parse_exif_dt(exif_rec.get("CreateDate"), local_tz)
            or parse_exif_dt(exif_rec.get("MediaCreateDate"), local_tz)
        )
        msg_dt = parse_utc_to_local(file_earliest_ts.get(fn, ""), local_tz)

        if orig_dt is not None:
            final_dt = orig_dt
            exif_stats["preserved_original_exif_date"] += 1
        elif msg_dt is not None:
            final_dt = msg_dt
            if enrich_exif:
                if ext in (".jpg", ".jpeg"):
                    if piexif is None:
                        exif_stats["mtime_only_no_piexif"] += 1
                    elif stamp_jpeg_exif_lossless(dst_path, msg_dt):
                        exif_stats["stamped_jpeg_exif_date"] += 1
                    else:
                        exif_stats["stamp_failed"] += 1
                elif ext in (".heic", ".heif", ".png", ".webp", ".mp4", ".3gp", ".3gpp"):
                    exiftool_non_jpeg_jobs.append((dst_path, msg_dt))
                else:
                    exif_stats["mtime_only_format"] += 1
        else:
            final_dt = None

        if final_dt is not None:
            file_final_dt[dst_path] = final_dt

        lat_raw = exif_rec.get("GPSLatitude")
        lon_raw = exif_rec.get("GPSLongitude")
        gps_lat_val = None
        gps_lon_val = None
        try:
            if lat_raw not in (None, "") and lon_raw not in (None, ""):
                gps_lat_val = float(lat_raw)
                gps_lon_val = float(lon_raw)
        except (ValueError, TypeError):
            gps_lat_val = None
            gps_lon_val = None
        has_gps = 1 if (gps_lat_val is not None and gps_lon_val is not None) else 0
        if has_gps:
            exif_stats["preserved_gps_location"] += 1

        cam = " ".join(
            str(x).strip()
            for x in (exif_rec.get("Make"), exif_rec.get("Model"))
            if x and str(x).strip()
        )
        file_meta_for_db[fn] = {
            "category": cat,
            "rel_path": f"{cat}/{fn}",
            "labels": ", ".join(detected_labels.get(fn, [])),
            "exif_date": final_dt.strftime("%Y-%m-%d %H:%M:%S") if final_dt else "",
            "has_original_exif": 1 if orig_dt is not None else 0,
            "has_gps": has_gps,
            "gps_lat": gps_lat_val,
            "gps_lon": gps_lon_val,
            "camera_model": cam,
        }

    # Batch-stamp non-JPEG photos & videos via exiftool if available
    if exiftool_non_jpeg_jobs:
        exiftool_bin = shutil.which("exiftool")
        if exiftool_bin:
            print(
                f"Batch-stamping EXIF/CreateDate on {len(exiftool_non_jpeg_jobs):,} non-JPEG files via exiftool...",
                flush=True,
            )
            with tempfile.NamedTemporaryFile("w", suffix=".args", delete=False, encoding="utf-8") as af:
                arg_path = af.name
                for path, dt in exiftool_non_jpeg_jobs:
                    dt_str = dt.strftime("%Y:%m:%d %H:%M:%S")
                    off_str = format_exif_offset(dt)
                    af.write("-overwrite_original\n")
                    af.write("-charset\nfilename=utf8\n")
                    af.write(f"-DateTimeOriginal={dt_str}\n")
                    af.write(f"-CreateDate={dt_str}\n")
                    af.write(f"-ModifyDate={dt_str}\n")
                    af.write(f"-OffsetTimeOriginal={off_str}\n")
                    af.write(f"{path}\n")
                    af.write("-execute\n")
                af.write("-stay_open\nFalse\n")
            try:
                subprocess.run(
                    [exiftool_bin, "-stay_open", "True", "-@", arg_path, "-common_args", "-q", "-m"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                exif_stats["stamped_other_exif_date"] += len(exiftool_non_jpeg_jobs)
            finally:
                if os.path.exists(arg_path):
                    os.remove(arg_path)
        else:
            exif_stats["mtime_only_no_exiftool"] += len(exiftool_non_jpeg_jobs)

    # Apply exact filesystem timestamps (os.utime) after all EXIF writes finish
    for path, dt in file_final_dt.items():
        try:
            ts = dt.timestamp()
            os.utime(path, (ts, ts))
        except OSError:
            pass

    # 4. Copy & enrich messages.sqlite
    print("Enriching messages.sqlite with photo categories, labels, EXIF dates, and GPS...", flush=True)
    dst_db = os.path.join(dst_archive, "messages.sqlite")
    shutil.copy2(src_db, dst_db)
    conn = sqlite3.connect(dst_db)
    try:
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(attachments)").fetchall()}
        for col_name, col_def in [
            ("category", "category TEXT NOT NULL DEFAULT ''"),
            ("rel_path", "rel_path TEXT NOT NULL DEFAULT ''"),
            ("detected_labels", "detected_labels TEXT NOT NULL DEFAULT ''"),
            ("exif_date", "exif_date TEXT NOT NULL DEFAULT ''"),
            ("has_original_exif", "has_original_exif INTEGER NOT NULL DEFAULT 0"),
            ("has_gps", "has_gps INTEGER NOT NULL DEFAULT 0"),
            ("gps_lat", "gps_lat REAL"),
            ("gps_lon", "gps_lon REAL"),
            ("camera_model", "camera_model TEXT NOT NULL DEFAULT ''"),
        ]:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE attachments ADD COLUMN {col_def}")

        update_rows = [
            (
                m["category"],
                m["rel_path"],
                m["labels"],
                m["exif_date"],
                m["has_original_exif"],
                m["has_gps"],
                m["gps_lat"],
                m["gps_lon"],
                m["camera_model"],
                fn,
            )
            for fn, m in file_meta_for_db.items()
        ]
        conn.executemany(
            """
            UPDATE attachments
            SET category = ?, rel_path = ?, detected_labels = ?, exif_date = ?,
                has_original_exif = ?, has_gps = ?, gps_lat = ?, gps_lon = ?, camera_model = ?
            WHERE filename = ?
            """,
            update_rows,
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_att_category ON attachments (category, timestamp)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_att_conv_cat ON attachments (conversation_id, category, timestamp)")

        # Rebuild FTS index so detected labels and categories are searchable too
        conn.execute("DROP TABLE IF EXISTS messages_fts")
        conn.execute(
            """
            CREATE VIRTUAL TABLE messages_fts USING fts5(
                body,
                subject,
                sender,
                attachment_names,
                tokenize='unicode61'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO messages_fts (rowid, body, subject, sender, attachment_names)
            SELECT
                m.id,
                m.body,
                m.subject,
                m.sender,
                COALESCE((
                    SELECT group_concat(a.original_name || ' ' || a.filename || ' ' || a.detected_labels || ' ' || a.category, ' ')
                    FROM attachments a
                    WHERE a.message_id = m.id
                ), '')
            FROM messages m
            """
        )
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('optimize')")
        conn.commit()
    finally:
        conn.close()

    # 5. Copy static index.html, conversations/, conversations_md/, and update media paths to ../media/<category>/<filename>
    print("Updating static HTML & Markdown conversation links to categorized media paths...", flush=True)
    src_index = os.path.join(src_extracted, "index.html")
    if os.path.isfile(src_index):
        shutil.copy2(src_index, os.path.join(dst_archive, "index.html"))

    for sub in ("conversations", "conversations_md"):
        src_sub = os.path.join(src_extracted, sub)
        if not os.path.isdir(src_sub):
            continue
        dst_sub = os.path.join(dst_archive, sub)
        os.makedirs(dst_sub, exist_ok=True)
        for fn in os.listdir(src_sub):
            src_file = os.path.join(src_sub, fn)
            if not os.path.isfile(src_file):
                continue
            with open(src_file, "r", encoding="utf-8") as f:
                text = f.read()

            def _repl(match):
                raw_target = match.group(1)
                decoded = unquote(raw_target)
                meta = file_meta_for_db.get(decoded)
                if meta:
                    return f"../media/{meta['category']}/{quote(decoded)}"
                return match.group(0)

            updated = re.sub(r"\.\./media/([^\"')\s]+)", _repl, text)
            with open(os.path.join(dst_sub, fn), "w", encoding="utf-8") as f:
                f.write(updated)

    # Save enriched summary.json
    cat_counts = Counter(categories.values())
    src_summary = os.path.join(src_extracted, "summary.json")
    if os.path.isfile(src_summary):
        with open(src_summary, "r", encoding="utf-8") as sf:
            summary = json.load(sf)
    else:
        summary = {}
    summary["categorized_media_counts"] = dict(sorted(cat_counts.items()))
    summary["exif_enrichment"] = dict(exif_stats)
    summary["heic_previews_generated"] = len(os.listdir(heic_preview_dir))
    summary["organization_elapsed_seconds"] = round(time.time() - t0, 2)
    with open(os.path.join(dst_archive, "summary.json"), "w", encoding="utf-8") as sf:
        json.dump(summary, sf, indent=2)

    print("\n=== Organization & EXIF Enrichment Complete ===", flush=True)
    print(f"Elapsed: {summary['organization_elapsed_seconds']}s")
    print("Categories:", json.dumps(summary["categorized_media_counts"], indent=2))
    print("EXIF Stats:", json.dumps(summary["exif_enrichment"], indent=2))
    print("HEIC previews:", summary["heic_previews_generated"])
    return summary
