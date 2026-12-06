"""
Unified command-line interface for Android Messages Backup Manager (`ambm`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

from android_messages_backup_manager import __version__, upstream_bridge
from android_messages_backup_manager.db_builder import build_database
from android_messages_backup_manager.extractor import extract_conversations_and_media
from android_messages_backup_manager.organizer import organize_and_tag_archive
from android_messages_backup_manager.packager import install_standalone_viewer, package_archive
from android_messages_backup_manager.sample_data import generate_sample_xml
from android_messages_backup_manager.verifier import verify_archive
from android_messages_backup_manager.viewer_server import run_server


def _cmd_extract(args: argparse.Namespace) -> int:
    input_path = os.path.abspath(args.input)
    output_dir = os.path.abspath(args.output)

    if args.backup_type == "calls":
        mod = upstream_bridge.require_upstream_module("call_log_generator", args.extractor_path)
        mod.create_call_log(input_path)
        return 0

    if args.backup_type == "vcf":
        mod = upstream_bridge.require_upstream_module("contacts_vcard_extractor", args.extractor_path)
        mod.reconstruct_vcf_media(input_path, output_dir)
        return 0

    if args.media_only or args.backup_type == "sms":
        mod = upstream_bridge.require_upstream_module("mms_media_extractor", args.extractor_path)
        input_dir = os.path.dirname(input_path) if os.path.isfile(input_path) else input_path
        mod.reconstruct_mms_media(
            input_dir,
            output_dir,
            args.images,
            args.videos,
            args.audio,
            args.pdfs,
        )
        return 0

    extract_conversations_and_media(
        input_path=input_path,
        output_dir=output_dir,
        process_image=args.images,
        process_video=args.videos,
        process_audio=args.audio,
        process_pdf=args.pdfs,
        output_format=args.format,
        overwrite=args.overwrite,
    )
    return 0


def _cmd_build_db(args: argparse.Namespace) -> int:
    stats = build_database(args.extracted_dir, args.db)
    print(
        f"Built {stats['db_path']} ({stats['db_size_mb']} MB) in {stats['elapsed_seconds']}s: "
        f"{stats['conversations']} conversations, {stats['messages']:,} messages, "
        f"{stats['attachments']:,} attachment links."
    )
    return 0


def _cmd_organize(args: argparse.Namespace) -> int:
    organize_and_tag_archive(
        extracted_dir=args.input,
        output_dir=args.output,
        timezone_name=args.timezone,
        cache_dir=args.cache_dir,
        skip_ai=args.skip_ai,
        enrich_exif=not args.no_exif,
        generate_heic_previews=not args.no_heic_previews,
        yolo_model_path=args.yolo_model,
        overwrite=args.overwrite,
    )
    return 0


def _cmd_view(args: argparse.Namespace) -> int:
    archive_dir = os.path.abspath(args.archive_dir)
    db_path = os.path.join(archive_dir, "messages.sqlite")
    if not os.path.isfile(db_path) and os.path.isfile(os.path.join(archive_dir, "index.html")):
        print("messages.sqlite not found; building it automatically from extracted HTML...", flush=True)
        build_database(archive_dir, db_path)
    return run_server(
        archive_dir=archive_dir,
        host=args.host,
        port=args.port,
        open_browser=args.open_browser,
        timezone_name=args.timezone,
        title=args.title,
        owner_name=args.owner_name,
    )


def _cmd_verify(args: argparse.Namespace) -> int:
    report = verify_archive(args.archive_dir, write_html_report=args.html)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _cmd_package(args: argparse.Namespace) -> int:
    if args.viewer_only:
        created = install_standalone_viewer(args.archive_dir)
        print(f"Installed standalone viewer files into {os.path.abspath(args.archive_dir)} ({len(created)} items).")
        return 0

    produced = package_archive(
        archive_dir=args.archive_dir,
        output_dir=args.output,
        archive_name=args.name,
        build_fast_search=not args.skip_fast_search,
        build_google_photos=not args.skip_google_photos,
        build_complete=not args.skip_complete,
    )
    print("Created archive bundles:")
    for label, path in produced.items():
        size_mb = os.path.getsize(path) / (1024 * 1024)
        print(f"  - {label}: {path} ({size_mb:.2f} MB)")
    return 0


def _cmd_generate_sample(args: argparse.Namespace) -> int:
    out_path = generate_sample_xml(args.output)
    print(f"Generated synthetic SMS/MMS/RCS test backup XML at: {out_path}")
    return 0


def _cmd_pipeline(args: argparse.Namespace) -> int:
    out_root = os.path.abspath(args.output)
    extracted_dir = os.path.join(out_root, "extracted")
    archive_dir = os.path.join(out_root, "archive") if args.organize else extracted_dir

    print("Step 1/4: Extracting conversations and deduplicated media...", flush=True)
    extract_conversations_and_media(
        input_path=os.path.abspath(args.input),
        output_dir=extracted_dir,
        output_format="both",
        overwrite=args.overwrite,
    )

    print("Step 2/4: Building SQLite FTS5 search database...", flush=True)
    build_database(extracted_dir)

    if args.organize:
        print("Step 3/4: Organizing media & enriching EXIF timestamps...", flush=True)
        organize_and_tag_archive(
            extracted_dir=extracted_dir,
            output_dir=archive_dir,
            timezone_name=args.timezone,
            cache_dir=args.cache_dir,
            skip_ai=args.skip_ai,
            yolo_model_path=args.yolo_model,
            overwrite=args.overwrite,
        )
    else:
        print("Step 3/4: Skipping organization (--no-organize).", flush=True)

    print("Step 4/4: Verifying archive & installing standalone viewer...", flush=True)
    report = verify_archive(archive_dir, write_html_report=True)
    install_standalone_viewer(archive_dir)
    if not report["ok"]:
        print("WARNING: Verification detected issues:", json.dumps(report, indent=2), flush=True)

    if args.package:
        zips_dir = os.path.join(out_root, "zips")
        produced = package_archive(
            archive_dir=archive_dir,
            output_dir=zips_dir,
            archive_name=args.name,
        )
        print("Created ZIP bundles:", json.dumps(produced, indent=2), flush=True)

    print(f"\nArchive ready at: {archive_dir}", flush=True)
    if args.view:
        return run_server(
            archive_dir=archive_dir,
            host=args.host,
            port=args.port,
            open_browser=True,
            timezone_name=args.timezone,
            title=args.title,
            owner_name=args.owner_name,
        )
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ambm",
        description=(
            "Android Messages Backup Manager — extract, index, organize, verify, "
            "package, and browse Android SMS/MMS/RCS backups created by SMS Backup & Restore."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # extract
    p_ext = sub.add_parser("extract", help="Extract conversations (HTML/MD) and MMS media from XML backup(s)")
    p_ext.add_argument("-i", "--input", required=True, help="Path to an SMS Backup & Restore XML file or directory")
    p_ext.add_argument("-o", "--output", required=True, help="Output directory for extracted files")
    p_ext.add_argument(
        "-t",
        "--backup-type",
        choices=["messages", "sms", "calls", "vcf"],
        default="messages",
        help="Extraction mode: 'messages' (default, conversations + media), or upstream 'sms'/'calls'/'vcf'",
    )
    p_ext.add_argument("--format", choices=["html", "md", "both"], default="both", help="Transcript format (default: both)")
    p_ext.add_argument("--overwrite", action="store_true", help="Allow writing into a non-empty output directory")
    p_ext.add_argument("--no-images", action="store_false", dest="images", help="Skip image attachments")
    p_ext.add_argument("--no-videos", action="store_false", dest="videos", help="Skip video attachments")
    p_ext.add_argument("--no-audio", action="store_false", dest="audio", help="Skip audio attachments")
    p_ext.add_argument("--no-pdfs", action="store_false", dest="pdfs", help="Skip PDF attachments")
    p_ext.add_argument("--media-only", action="store_true", help="Delegate to upstream mms_media_extractor (media only)")
    p_ext.add_argument("--extractor-path", default=None, help="Optional path to SMS-backup-and-restore-extractor checkout")
    p_ext.set_defaults(func=_cmd_extract)

    # build-db
    p_db = sub.add_parser("build-db", help="Build queryable SQLite + FTS5 database from extracted HTML archive")
    p_db.add_argument("-d", "--extracted-dir", required=True, help="Directory containing index.html and conversations/")
    p_db.add_argument("--db", default=None, help="Output SQLite path (default: <extracted-dir>/messages.sqlite)")
    p_db.set_defaults(func=_cmd_build_db)

    # organize
    p_org = sub.add_parser(
        "organize",
        help="Categorize media for Google Photos, preserve/stamp EXIF timestamps, generate HEIC previews, and enrich SQLite",
    )
    p_org.add_argument("-i", "--input", required=True, help="Extracted directory containing media/ and messages.sqlite")
    p_org.add_argument("-o", "--output", required=True, help="Destination directory for organized archive")
    p_org.add_argument("--timezone", default="local", help="Timezone for EXIF stamping (IANA name or 'local')")
    p_org.add_argument("--cache-dir", default=None, help="Optional cache directory for EXIF & AI checkpoints")
    p_org.add_argument("--skip-ai", action="store_true", help="Skip YOLOv8n People & Pets classification")
    p_org.add_argument("--no-exif", action="store_true", help="Skip writing EXIF timestamps to files")
    p_org.add_argument("--no-heic-previews", action="store_true", help="Skip generating JPEG previews for HEIC images")
    p_org.add_argument("--yolo-model", default=None, help="Path to yolov8n.onnx or yolov8n.pt model")
    p_org.add_argument("--overwrite", action="store_true", help="Replace output directory if non-empty")
    p_org.set_defaults(func=_cmd_organize)

    # view
    p_view = sub.add_parser("view", help="Launch the local Android Messages Material You web viewer")
    p_view.add_argument("-d", "--archive-dir", required=True, help="Archive directory containing messages.sqlite")
    p_view.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_view.add_argument("--port", type=int, default=8765, help="Preferred port (default: 8765)")
    p_view.add_argument("--timezone", default="local", help="Display timezone (IANA name or 'local')")
    p_view.add_argument("--title", default="Android Messages Archive", help="Title shown in the web UI")
    p_view.add_argument("--owner-name", default="Me", help="Label for sent messages in search results")
    p_view.add_argument("--open-browser", action="store_true", help="Open default browser automatically")
    p_view.set_defaults(func=_cmd_view)

    # verify
    p_ver = sub.add_parser("verify", help="Verify archive integrity, media files, and HTML links")
    p_ver.add_argument("-d", "--archive-dir", required=True, help="Archive directory to verify")
    p_ver.add_argument("--html", action="store_true", help="Write Backup_Verification_Report.html into archive directory")
    p_ver.set_defaults(func=_cmd_verify)

    # package
    p_pkg = sub.add_parser("package", help="Bundle standalone viewer launchers and portable ZIP archives")
    p_pkg.add_argument("-d", "--archive-dir", required=True, help="Archive directory containing messages.sqlite")
    p_pkg.add_argument("-o", "--output", default="zips", help="Output directory for ZIP bundles (default: ./zips)")
    p_pkg.add_argument("--name", default="Android_Messages_Archive", help="Filename prefix for generated ZIP files")
    p_pkg.add_argument("--viewer-only", action="store_true", help="Only install standalone viewer & OS launchers into archive-dir")
    p_pkg.add_argument("--skip-fast-search", action="store_true", help="Skip Fast Search Bundle ZIP")
    p_pkg.add_argument("--skip-google-photos", action="store_true", help="Skip Google Photos Ready ZIPs")
    p_pkg.add_argument("--skip-complete", action="store_true", help="Skip Complete Archive ZIP")
    p_pkg.set_defaults(func=_cmd_package)

    # generate-sample
    p_gen = sub.add_parser("generate-sample", help="Generate a synthetic fake SMS/MMS/RCS XML backup for safe testing")
    p_gen.add_argument("-o", "--output", default="sms-sample-backup.xml", help="Output XML path")
    p_gen.set_defaults(func=_cmd_generate_sample)

    # pipeline
    p_pipe = sub.add_parser("pipeline", help="Run the full workflow: extract -> build-db -> organize -> verify -> view")
    p_pipe.add_argument("-i", "--input", required=True, help="Path to SMS Backup & Restore XML file or directory")
    p_pipe.add_argument("-o", "--output", required=True, help="Output root directory")
    p_pipe.add_argument("--no-organize", action="store_false", dest="organize", help="Skip media organization & EXIF stamping")
    p_pipe.add_argument("--skip-ai", action="store_true", help="Skip YOLOv8n People & Pets AI tagging during organize")
    p_pipe.add_argument("--package", action="store_true", help="Also build distributable ZIP bundles")
    p_pipe.add_argument("--view", action="store_true", help="Open the interactive web viewer when finished")
    p_pipe.add_argument("--name", default="Android_Messages_Archive", help="ZIP bundle prefix when --package is set")
    p_pipe.add_argument("--timezone", default="local", help="Timezone (IANA name or 'local')")
    p_pipe.add_argument("--cache-dir", default=None, help="Optional cache directory for EXIF/AI checkpoints")
    p_pipe.add_argument("--yolo-model", default=None, help="Optional path to yolov8n.onnx or yolov8n.pt")
    p_pipe.add_argument("--host", default="127.0.0.1")
    p_pipe.add_argument("--port", type=int, default=8765)
    p_pipe.add_argument("--title", default="Android Messages Archive")
    p_pipe.add_argument("--owner-name", default="Me")
    p_pipe.add_argument("--overwrite", action="store_true", help="Allow overwriting existing output folders")
    p_pipe.set_defaults(func=_cmd_pipeline)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
