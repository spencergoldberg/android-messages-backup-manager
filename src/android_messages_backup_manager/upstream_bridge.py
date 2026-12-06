"""
Bridge to the upstream SMS-backup-and-restore-extractor dependency:
https://github.com/raleighlittles/SMS-backup-and-restore-extractor

When the repository is cloned with submodules (`git clone --recurse-submodules`),
the upstream repository lives at `vendor/SMS-backup-and-restore-extractor`.
Users may also point to a custom checkout via `SMS_EXTRACTOR_PATH`.

If the upstream checkout is not initialized (for example, when installed from a
wheel without submodules), this module provides compatible fallback constants
and filename helpers so conversation extraction continues to work seamlessly,
while giving clear instructions when upstream-only modes (media-only, calls,
vcf) are requested.
"""

from __future__ import annotations

import datetime
import hashlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional, Set

UPSTREAM_REPO_URL = "https://github.com/raleighlittles/SMS-backup-and-restore-extractor"
SMS_BACKUP_RESTORE_PLAY_URL = (
    "https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore&hl=en_US&pli=1"
)

# Fallback constants mirroring upstream src/mms_media_extractor.py
DEFAULT_CONTENT_TYPES: Set[str] = {"image", "video", "audio", "application"}
DEFAULT_IMAGE_SUBTYPES: Set[str] = {
    "avif", "bmp", "gif", "heic", "heif", "jpeg", "pjpeg", "png", "tiff", "webp", "x-icon", "*"
}
DEFAULT_VIDEO_SUBTYPES: Set[str] = {
    "3gpp", "avi", "mp4", "mpeg", "ogg", "quicktime", "webm", "x-ms-wmv", "x-flv"
}
DEFAULT_AUDIO_SUBTYPES: Set[str] = {
    "3gpp", "amr", "flac", "mp4", "mpeg", "ogg", "webm", "wav"
}
DEFAULT_APPLICATION_SUBTYPES: Set[str] = {"pdf"}

MAX_FILENAME_LENGTH = 200
MAX_FULLPATH_LENGTH = 252


def find_upstream_repo(explicit_path: Optional[str] = None) -> Optional[Path]:
    """Locate the SMS-backup-and-restore-extractor checkout if available."""
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_path = os.environ.get("SMS_EXTRACTOR_PATH")
    if env_path:
        candidates.append(Path(env_path))

    # Relative to source tree: <repo>/src/android_messages_backup_manager/upstream_bridge.py
    pkg_dir = Path(__file__).resolve().parent
    for parent in (pkg_dir, pkg_dir.parent, pkg_dir.parent.parent):
        candidates.append(parent / "vendor" / "SMS-backup-and-restore-extractor")
        candidates.append(parent / "SMS-backup-and-restore-extractor")

    # Relative to current working directory
    cwd = Path.cwd()
    candidates.append(cwd / "vendor" / "SMS-backup-and-restore-extractor")
    candidates.append(cwd / "SMS-backup-and-restore-extractor")

    for cand in candidates:
        if (cand / "src" / "mms_media_extractor.py").is_file():
            return cand.resolve()
    return None


def load_upstream_module(module_name: str, explicit_path: Optional[str] = None) -> Optional[ModuleType]:
    """
    Dynamically load a module from vendor/SMS-backup-and-restore-extractor/src/.

    Example: `load_upstream_module("mms_media_extractor")`
    """
    repo = find_upstream_repo(explicit_path)
    if repo is None:
        return None
    mod_file = repo / "src" / f"{module_name}.py"
    if not mod_file.is_file():
        return None

    repo_str = str(repo)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)

    full_name = f"_upstream_sms_extractor_{module_name}"
    if full_name in sys.modules:
        return sys.modules[full_name]

    spec = importlib.util.spec_from_file_location(full_name, str(mod_file))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    try:
        spec.loader.exec_module(mod)
    except SyntaxError:
        sys.modules.pop(full_name, None)
        return None
    return mod


def require_upstream_module(module_name: str, explicit_path: Optional[str] = None) -> ModuleType:
    """Load an upstream module or raise a helpful RuntimeError explaining how to initialize the submodule."""
    repo = find_upstream_repo(explicit_path)
    if repo is not None and sys.version_info < (3, 12):
        mod = load_upstream_module(module_name, explicit_path)
        if mod is not None:
            return mod
        raise RuntimeError(
            f"Upstream SMS-backup-and-restore-extractor module '{module_name}' requires Python 3.12+ "
            f"(current interpreter is Python {sys.version_info.major}.{sys.version_info.minor}).\n"
            f"Either upgrade to Python 3.12+, or run standard conversation extraction (`ambm extract`) "
            f"which supports Python 3.10+."
        )
    mod = load_upstream_module(module_name, explicit_path)
    if mod is None:
        raise RuntimeError(
            f"Upstream SMS-backup-and-restore-extractor module '{module_name}' was not found.\n"
            f"Initialize the git submodule with:\n"
            f"  git submodule update --init --recursive\n"
            f"Or clone {UPSTREAM_REPO_URL} and pass --extractor-path / set SMS_EXTRACTOR_PATH."
        )
    return mod


def get_datetime_from_epoch_milliseconds(epoch_milliseconds: str) -> str:
    """Format epoch milliseconds in UTC as YYYYMMDD-HHMMSS for deterministic cross-platform filenames."""
    dt = datetime.datetime.fromtimestamp(int(epoch_milliseconds) / 1000.0, tz=datetime.timezone.utc)
    return dt.strftime("%Y%m%d-%H%M%S")


def safe_filename(base_dir: str, filename: str, max_len: int = MAX_FILENAME_LENGTH) -> str:
    """Shorten overly long filenames (especially for Windows MAX_PATH compatibility)."""
    full_path = os.path.join(base_dir, filename)
    if len(full_path) <= MAX_FULLPATH_LENGTH and len(filename) <= max_len:
        return filename

    base, ext = os.path.splitext(filename)
    hashed = hashlib.md5(base.encode("utf-8")).hexdigest()[:8]
    short_base = base[:50]
    short_filename = f"{short_base}_{hashed}{ext}"

    full_path = os.path.join(base_dir, short_filename)
    if len(full_path) > MAX_FULLPATH_LENGTH:
        short_filename = hashed + ext

    return short_filename


def handle_duplicate_name(base_dir: str, filename: str) -> str:
    """Return a non-colliding file path inside base_dir."""
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(base_dir, filename)
    i = 0
    while os.path.exists(candidate):
        i += 1
        candidate = os.path.join(base_dir, f"{base}-{i}{ext}")
    return candidate


def get_base_mime_sets(explicit_path: Optional[str] = None) -> tuple[Set[str], Set[str], Set[str], Set[str], Set[str]]:
    """Return (CONTENT_TYPES, IMAGE_SUBTYPES, VIDEO_SUBTYPES, AUDIO_SUBTYPES, APPLICATION_SUBTYPES)."""
    mod = load_upstream_module("mms_media_extractor", explicit_path)
    if mod is not None:
        return (
            set(getattr(mod, "CONTENT_TYPES", DEFAULT_CONTENT_TYPES)),
            set(getattr(mod, "IMAGE_SUBTYPES", DEFAULT_IMAGE_SUBTYPES)),
            set(getattr(mod, "VIDEO_SUBTYPES", DEFAULT_VIDEO_SUBTYPES)),
            set(getattr(mod, "AUDIO_SUBTYPES", DEFAULT_AUDIO_SUBTYPES)),
            set(getattr(mod, "APPLICATION_SUBTYPES", DEFAULT_APPLICATION_SUBTYPES)),
        )
    return (
        set(DEFAULT_CONTENT_TYPES),
        set(DEFAULT_IMAGE_SUBTYPES),
        set(DEFAULT_VIDEO_SUBTYPES),
        set(DEFAULT_AUDIO_SUBTYPES),
        set(DEFAULT_APPLICATION_SUBTYPES),
    )
