#!/usr/bin/env bash
# Package dist-app/Whisper Studio.app into a compressed DMG with an
# /Applications symlink. Run macapp/build_app.sh first (and, for a release,
# macapp/notarize.sh on the app). With SIGN_IDENTITY set to a Developer ID
# the DMG is signed too, ready for macapp/notarize.sh.
set -euo pipefail

MACAPP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$MACAPP_DIR/.." && pwd)"
BUILD_DIR="$REPO_ROOT/build-app"
DIST_DIR="$REPO_ROOT/dist-app"
APP_DIR="$DIST_DIR/Whisper Studio.app"
# codesign_retry: signing that survives an unanswered timestamp request.
. "$MACAPP_DIR/sign_retry.sh"

[[ -d "$APP_DIR" ]] || { echo "ERROR: $APP_DIR not found, run macapp/build_app.sh first" >&2; exit 1; }

# Version, same rule as build_app.sh: git describe. Outside a git checkout
# there is no version to derive, so packaging stops (APP_VERSION still wins).
# APP_VERSION overrides the derived version verbatim (e.g. a feature build
# labelled 2.6.0-sonic); VERSION_SUFFIX appends to whatever was derived.
if [[ -n "${APP_VERSION:-}" ]]; then
    VERSION="$APP_VERSION"
else
    VERSION="$(git -C "$REPO_ROOT" describe --tags --always)" \
        || { echo "ERROR: cannot derive a version (not a git checkout); set APP_VERSION" >&2; exit 1; }
    VERSION="${VERSION#v}"
fi
VERSION="${VERSION}${VERSION_SUFFIX:-}"
# DMG filename must not contain path separators.
VERSION="${VERSION//\//-}"

STAGING="$BUILD_DIR/dmg-staging"
DMG_PATH="$DIST_DIR/WhisperStudio-${VERSION}.dmg"

echo "==> Staging DMG contents"
rm -rf "$STAGING"
mkdir -p "$STAGING"
# Clone rather than copy: the bundle is several GB (a full Python runtime
# plus the speech models), and a real copy needs that much free space again
# just to stage it. APFS clones cost nothing until something is written.
cp -Rc "$APP_DIR" "$STAGING/"
ln -s /Applications "$STAGING/Applications"
# First-launch instructions for recipients of an ad-hoc build (how to clear
# the Gatekeeper warning). A Developer ID build opens without them.
SIGN_IDENTITY="${SIGN_IDENTITY:--}"
README_SRC="$MACAPP_DIR/dmg-readme.txt"
if [[ "$SIGN_IDENTITY" == "-" && -f "$README_SRC" ]]; then
    cp "$README_SRC" "$STAGING/Open me first.txt"
fi

echo "==> Creating $DMG_PATH"
# ULMO (lzma) instead of UDZO (zlib level 1): about a third smaller for this
# bundle. It needs macOS 10.15 or later to open, and the app needs 14.
hdiutil create \
    -volname "Whisper Studio" \
    -srcfolder "$STAGING" \
    -format ULMO \
    -ov \
    "$DMG_PATH"

rm -rf "$STAGING"

if [[ "$SIGN_IDENTITY" != "-" ]]; then
    echo "==> Signing the DMG ($SIGN_IDENTITY)"
    codesign_retry --force --timestamp --sign "$SIGN_IDENTITY" "$DMG_PATH" \
        || { echo "ERROR: signing the DMG failed" >&2; exit 1; }
    codesign --verify --strict "$DMG_PATH"
fi
echo "==> Done: $DMG_PATH"
