#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-0.4.0}"
PACKAGE_NAME="mili-door-setup-$VERSION"
OUTPUT_DIR="$PROJECT_DIR/dist"
STAGING_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGING_DIR"' EXIT

mkdir -p "$OUTPUT_DIR" "$STAGING_DIR/$PACKAGE_NAME/setup"
for file in gateway.py local_io.py protocol.py rtsp_inproc.py requirements.txt config.example.json; do
  cp "$PROJECT_DIR/$file" "$STAGING_DIR/$PACKAGE_NAME/$file"
done
for path in __init__.py admin_helper.py app.py install.sh sudoers systemd web; do
  cp -R "$PROJECT_DIR/setup/$path" "$STAGING_DIR/$PACKAGE_NAME/setup/"
done
cp -R "$PROJECT_DIR/docs" "$STAGING_DIR/$PACKAGE_NAME/"
cp -R "$PROJECT_DIR/home-assistant" "$STAGING_DIR/$PACKAGE_NAME/"
cp "$PROJECT_DIR/README.md" "$STAGING_DIR/$PACKAGE_NAME/README.md"
find "$STAGING_DIR/$PACKAGE_NAME" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$STAGING_DIR/$PACKAGE_NAME" -type f -name '*.pyc' -delete

private_ipv4='10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}'
if LC_ALL=C grep -ERn "$private_ipv4" "$STAGING_DIR/$PACKAGE_NAME"; then
  printf 'Refusing to build: release files contain a private IPv4 address.\n' >&2
  exit 1
fi

resident_specific='xiaomi_cn_[0-9]+|mobile_app_[a-z0-9][a-z0-9_]*'
if LC_ALL=C grep -ERn "$resident_specific" "$STAGING_DIR/$PACKAGE_NAME"; then
  printf 'Refusing to build: release files contain a resident-specific entity.\n' >&2
  exit 1
fi

full_mac='([0-9a-f]{2}:){5}[0-9a-f]{2}'
mac_matches="$(LC_ALL=C grep -ERn "$full_mac" "$STAGING_DIR/$PACKAGE_NAME" | grep -v '00:00:00:00:00:00' || true)"
if [[ -n "$mac_matches" ]]; then
  printf '%s\n' "$mac_matches"
  printf 'Refusing to build: release files contain a full MAC address.\n' >&2
  exit 1
fi

PACKAGE_ROOT="$STAGING_DIR/$PACKAGE_NAME" OUTPUT_FILE="$OUTPUT_DIR/$PACKAGE_NAME.zip" python3 - <<'PY'
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(os.environ["PACKAGE_ROOT"])
output = Path(os.environ["OUTPUT_FILE"])
with ZipFile(output, "w", ZIP_DEFLATED) as archive:
    for path in sorted(root.rglob("*")):
        if path.is_file():
            archive.write(path, Path(root.name) / path.relative_to(root))
PY
printf '%s\n' "$OUTPUT_DIR/$PACKAGE_NAME.zip"
