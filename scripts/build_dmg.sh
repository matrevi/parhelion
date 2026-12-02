#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DIST_DIR="$REPO_ROOT/dist"
mkdir -p "$DIST_DIR"
# Keep in sync with bundle_app.sh: the bundle is assembled outside the repo so
# Spotlight/mdworker cannot re-register it next to the installed app.
BUILD_DIR="${PARHELION_BUILD_DIR:-${TMPDIR:-/tmp}/parhelion-build}"
APP_BUNDLE="$BUILD_DIR/Parhelion.app"

REPO_VERSION="$("$SCRIPT_DIR/bundle_app.sh" --print-version)"
VERSION="${1:-$REPO_VERSION}"
if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Error: cannot resolve a valid semantic version (got '$VERSION'); pass it as \$1" >&2
    exit 1
fi

bundle_version() {
    plutil -extract CFBundleShortVersionString raw -o - "$APP_BUNDLE/Contents/Info.plist" 2>/dev/null || true
}

BUNDLE_VERSION="$(bundle_version)"
# A cached $TMPDIR bundle from an older release must not be packaged under the new
# version number: rebuild whenever it is missing, explicitly requested, or stale.
if [[ "${REBUILD_APP:-0}" == "1" || "$BUNDLE_VERSION" != "$REPO_VERSION" ]]; then
    echo "==> Building Parhelion.app before DMG packaging (bundle=${BUNDLE_VERSION:-none} repo=$REPO_VERSION)..."
    "$SCRIPT_DIR/bundle_app.sh"
    BUNDLE_VERSION="$(bundle_version)"
fi
if [[ "$BUNDLE_VERSION" != "$REPO_VERSION" ]]; then
    echo "Error: built bundle version '${BUNDLE_VERSION:-none}' does not match opsb_core $REPO_VERSION" >&2
    exit 1
fi

ARCH="$(uname -m)"
DMG_NAME="Parhelion-v${VERSION}-${ARCH}.dmg"
DMG_PATH="$DIST_DIR/$DMG_NAME"
SHA_PATH="${DMG_PATH}.sha256"

echo "==> Packaging $DMG_NAME..."
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGE_DIR"' EXIT

ditto "$APP_BUNDLE" "$STAGE_DIR/Parhelion.app"
ln -s /Applications "$STAGE_DIR/Applications"

rm -f "$DMG_PATH" "$SHA_PATH"
hdiutil create \
    -volname "Parhelion ${VERSION}" \
    -srcfolder "$STAGE_DIR" \
    -ov \
    -format UDZO \
    -imagekey zlib-level=9 \
    "$DMG_PATH"

(
    cd "$DIST_DIR"
    shasum -a 256 "$DMG_NAME" > "$SHA_PATH"
)

echo "==> DMG ready: $DMG_PATH ($(du -h "$DMG_PATH" | awk '{print $1}'))"
cat "$SHA_PATH"
