#!/usr/bin/env bash
set -euo pipefail

# One-command macOS / Linux installer for android-messages-backup-manager
# Usage:
#   ./scripts/install_mac.sh          # Core + EXIF/HEIC media support (recommended)
#   ./scripts/install_mac.sh --ai     # Include YOLOv8n AI People & Pets photo tagging
#   ./scripts/install_mac.sh --core   # Minimal core install (lxml only)

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

EXTRAS="media"
for arg in "$@"; do
  case "$arg" in
    --ai|--full) EXTRAS="ai" ;;
    --core) EXTRAS="" ;;
    --dev) EXTRAS="media,dev" ;;
    -h|--help)
      echo "Usage: ./scripts/install_mac.sh [--core | --media (default) | --ai | --dev]"
      exit 0
      ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is not installed. Install Python 3.10+ from https://www.python.org/downloads/ or via Homebrew: brew install python"
  exit 1
fi

PY_OK="$(python3 -c 'import sys; print(int(sys.version_info >= (3, 10)))')"
if [ "$PY_OK" != "1" ]; then
  echo "Error: Python 3.10 or newer is required (found $(python3 --version))."
  exit 1
fi

if [ -f ".gitmodules" ] && [ ! -f "vendor/SMS-backup-and-restore-extractor/src/mms_media_extractor.py" ]; then
  if command -v git >/dev/null 2>&1; then
    echo "Initializing upstream SMS-backup-and-restore-extractor submodule..."
    git submodule update --init --recursive || true
  fi
fi

echo "Creating virtual environment in $REPO_ROOT/.venv ..."
python3 -m venv "$REPO_ROOT/.venv"
"$REPO_ROOT/.venv/bin/python" -m pip install --upgrade pip

if [ -n "$EXTRAS" ]; then
  echo "Installing android-messages-backup-manager[$EXTRAS]..."
  "$REPO_ROOT/.venv/bin/pip" install -e ".[$EXTRAS]"
else
  echo "Installing android-messages-backup-manager (core)..."
  "$REPO_ROOT/.venv/bin/pip" install -e "."
fi

if ! command -v exiftool >/dev/null 2>&1; then
  echo ""
  echo "Optional tip: Install ExifTool for HEIC/PNG/MP4 EXIF date stamping:"
  if command -v brew >/dev/null 2>&1; then
    echo "  brew install exiftool"
  else
    echo "  https://exiftool.org/"
  fi
fi

echo ""
echo "Installation complete!"
echo "Activate the environment with:"
echo "  source \"$REPO_ROOT/.venv/bin/activate\""
echo ""
echo "Quick test with fake synthetic data:"
echo "  ambm generate-sample -o /tmp/sample-sms.xml"
echo "  ambm pipeline -i /tmp/sample-sms.xml -o /tmp/sample-out --skip-ai --view --overwrite"
