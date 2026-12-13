#!/usr/bin/env bash
# Whisper Studio: macOS app bundle assembler.
#
# Builds dist-app/Whisper Studio.app: frontend, standalone Python runtime,
# Playwright Chromium (Live Preview), llama-server, ffmpeg, node, the
# JS/TS code tools (code-tools/), the compiled Swift shell, and signs
# everything. Idempotent: downloads are cached
# in build-app/downloads/ and completed stages are skipped on re-runs.
#
# Usage:
#   bash macapp/build_app.sh
#   SIGN_IDENTITY="Developer ID Application: ..." bash macapp/build_app.sh
#
# Apple Silicon (arm64) only, macOS 14+.
set -euo pipefail

# ---------------------------------------------------------------------------
# Pinned versions and checksums (all URLs verified 2026-08-03)
# ---------------------------------------------------------------------------

# python-build-standalone (astral-sh), CPython 3.13, arm64 macOS, stripped.
PYTHON_RELEASE_TAG="20260728"
PYTHON_VERSION="3.13.14"
PYTHON_TARBALL="cpython-${PYTHON_VERSION}+${PYTHON_RELEASE_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
PYTHON_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_RELEASE_TAG}/${PYTHON_TARBALL}"
PYTHON_SHA256="aa2a054f5e04bde63ae199e3bb6bbb634e457423efd294842deeb1299e7e5932"

# llama.cpp official release binaries: the build in server/local/llama_pin.env
# (LLAMA_TAG, LLAMA_SHA256), which setup.sh installs for a source checkout too.
# shellcheck source=../server/local/llama_pin.env
. "$(dirname "${BASH_SOURCE[0]}")/../server/local/llama_pin.env"
LLAMA_ASSET="llama-${LLAMA_TAG}-bin-macos-arm64.tar.gz"
LLAMA_URL="https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_TAG}/${LLAMA_ASSET}"

# ffmpeg: the build in macapp/ffmpeg_pin.env, which setup.sh installs
# for a source checkout too.
# shellcheck source=ffmpeg_pin.env
. "$(dirname "${BASH_SOURCE[0]}")/ffmpeg_pin.env"
# codesign_retry: signing that survives an unanswered timestamp request.
. "$(dirname "${BASH_SOURCE[0]}")/sign_retry.sh"
FFMPEG_ZIP_URL="${FFMPEG_BASE_URL}/ffmpeg.zip"

# Node.js official arm64 macOS build (only bin/node is bundled). The version is
# the one in .nvmrc, which setup.sh installs into the venv too; NODE_SHA256 is
# for that version, so a .nvmrc bump without a new checksum stops the build.
NODE_VERSION="v$(tr -d ' \n' < "$(dirname "${BASH_SOURCE[0]}")/../.nvmrc")"
NODE_TARBALL="node-${NODE_VERSION}-darwin-arm64.tar.gz"
NODE_URL="https://nodejs.org/dist/${NODE_VERSION}/${NODE_TARBALL}"
NODE_SHA256="d38bd5e5a2ddce6bbb5ce45e46e208337da4d51fffe611e567fd32073d6439f6"

# Signing: "-" = ad-hoc (default). Set SIGN_IDENTITY to a Developer ID
# Application identity for a distributable build.
SIGN_IDENTITY="${SIGN_IDENTITY:--}"
BUNDLE_ID="${BUNDLE_ID:-io.paukode.whisper-studio}"

# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

MACAPP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$MACAPP_DIR/.." && pwd)"
BUILD_DIR="$REPO_ROOT/build-app"
DL_DIR="$BUILD_DIR/downloads"
DIST_DIR="$REPO_ROOT/dist-app"

APP_DIR="$DIST_DIR/Whisper Studio.app"
CONTENTS_DIR="$APP_DIR/Contents"
RES_DIR="$CONTENTS_DIR/Resources"

mkdir -p "$DL_DIR" "$DIST_DIR"

log() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
substep() { printf '    %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# verify_sha <file> <sha256>
verify_sha() {
    echo "$2  $1" | shasum -a 256 -c - >/dev/null 2>&1
}

# download <url> <dest> [sha256]
# Cached: skips the download when dest exists (and matches the checksum, if
# one is given). A checksum mismatch on a cached file forces a re-download.
download() {
    local url="$1" dest="$2" sha="${3:-}"
    if [[ -f "$dest" ]]; then
        if [[ -z "$sha" ]] || verify_sha "$dest" "$sha"; then
            substep "cached: $(basename "$dest")"
            return 0
        fi
        substep "cached file failed checksum, re-downloading: $(basename "$dest")"
        rm -f "$dest"
    fi
    substep "downloading $(basename "$dest")"
    curl -fL --retry 3 --retry-delay 2 -o "$dest.part" "$url"
    if [[ -n "$sha" ]] && ! verify_sha "$dest.part" "$sha"; then
        rm -f "$dest.part"
        die "checksum mismatch for $url"
    fi
    mv "$dest.part" "$dest"
}

# is_macho <file>: true when the file starts with a Mach-O or fat magic.
is_macho() {
    local magic
    magic="$(xxd -p -l 4 "$1" 2>/dev/null || true)"
    case "$magic" in
        cffaedfe|cefaedfe|feedfacf|feedface|cafebabe|bebafeca) return 0 ;;
        *) return 1 ;;
    esac
}

[[ "$(uname -s)" == "Darwin" ]] || die "this script only runs on macOS"
[[ "$(uname -m)" == "arm64" ]] || die "Apple Silicon (arm64) only"
command -v curl >/dev/null || die "curl not found"
command -v rsync >/dev/null || die "rsync not found"
command -v codesign >/dev/null || die "codesign not found (install Command Line Tools)"

# Version, same rule as make_dmg.sh: git describe. Outside a git checkout
# there is no version to derive, so the build stops (APP_VERSION still wins).
if [[ -n "${APP_VERSION:-}" ]]; then
    VERSION="$APP_VERSION"
else
    VERSION="$(git -C "$REPO_ROOT" describe --tags --always)" \
        || die "cannot derive a version (not a git checkout); set APP_VERSION"
    VERSION="${VERSION#v}"
fi
# APP_VERSION overrides the derived version verbatim (e.g. a feature build
# labelled 2.6.0-sonic); VERSION_SUFFIX appends to whatever was derived.
VERSION="${VERSION}${VERSION_SUFFIX:-}"

log "Building Whisper Studio.app (version $VERSION, identity: $SIGN_IDENTITY)"

# ---------------------------------------------------------------------------
# Stage a: frontend
# ---------------------------------------------------------------------------

log "[a] Frontend build (npm run build)"
[[ -d "$REPO_ROOT/node_modules" ]] \
    || die "node_modules missing at $REPO_ROOT, run 'npm ci' (or npm install) first"
# vite build occasionally finishes writing static/dist but then the process
# hangs at 0% CPU instead of exiting (a known rollup/esbuild worker-teardown
# flake), which would stall the whole packaging build forever. So run it in the
# background, wait for vite's "built in" completion line, then reap the process
# if it lingers. A build that exits on its own must exit 0: a tsc error stops
# before vite, and the old static/dist it leaves behind must never ship.
FE_LOG="$BUILD_DIR/frontend-build.log"
mkdir -p "$BUILD_DIR"
(cd "$REPO_ROOT" && npm run build) > "$FE_LOG" 2>&1 &
FE_PID=$!
FE_DONE=0
for _ in $(seq 1 600); do          # up to 10 min for a cold tsc+vite
    if grep -q "built in" "$FE_LOG" 2>/dev/null; then FE_DONE=1; break; fi
    kill -0 "$FE_PID" 2>/dev/null || break   # process exited (clean or error)
    sleep 1
done
if [[ "$FE_DONE" == "1" ]]; then
    sleep 2                        # let vite flush the last asset writes
    if kill -0 "$FE_PID" 2>/dev/null; then
        substep "vite finished but did not exit; reaping the hung process"
        pkill -P "$FE_PID" 2>/dev/null || true
        kill "$FE_PID" 2>/dev/null || true
        sleep 1
        pkill -9 -P "$FE_PID" 2>/dev/null || true
        kill -9 "$FE_PID" 2>/dev/null || true
    fi
else
    # No completion line within the window. The observed second flake mode is
    # vite hanging at 0% CPU with NOTHING in the log (not even the tsc step's
    # errors), where an unbounded wait stalled packaging for hours. Reap and
    # fail loudly instead, the log tail below says what (if anything) ran.
    if kill -0 "$FE_PID" 2>/dev/null; then
        substep "frontend build produced no completion within 10 min; reaping"
        pkill -P "$FE_PID" 2>/dev/null || true
        kill "$FE_PID" 2>/dev/null || true
        sleep 1
        pkill -9 -P "$FE_PID" 2>/dev/null || true
        kill -9 "$FE_PID" 2>/dev/null || true
        tail -5 "$FE_LOG" 2>/dev/null || true
        die "frontend build hung (no output for 10 min), see $FE_LOG"
    fi
    wait "$FE_PID" || { tail -20 "$FE_LOG"; die "frontend build failed, see $FE_LOG"; }
fi
tail -3 "$FE_LOG" 2>/dev/null || true
[[ -f "$REPO_ROOT/static/dist/index.html" ]] \
    || die "frontend build produced no static/dist/index.html"

# ---------------------------------------------------------------------------
# Stage b: standalone Python runtime + backend dependencies
# ---------------------------------------------------------------------------

log "[b] Python runtime ($PYTHON_TARBALL)"
PY_DIR="$BUILD_DIR/python"
PY_BIN="$PY_DIR/bin/python3"
download "$PYTHON_URL" "$DL_DIR/$PYTHON_TARBALL" "$PYTHON_SHA256"
# The stamp names the extracted tarball, so a new pin re-extracts instead of
# reusing the previous runtime.
if [[ -x "$PY_BIN" && "$(cat "$PY_DIR/.tag" 2>/dev/null)" == "$PYTHON_TARBALL" ]]; then
    substep "runtime already extracted: $PY_DIR"
else
    rm -rf "$PY_DIR"
    tar -xzf "$DL_DIR/$PYTHON_TARBALL" -C "$BUILD_DIR"   # tarball root is python/
    [[ -x "$PY_BIN" ]] || die "python3 missing after extracting $PYTHON_TARBALL"
    echo "$PYTHON_TARBALL" > "$PY_DIR/.tag"
fi

REQ_STAMP="$PY_DIR/.requirements.sha256"
REQ_SHA="$(shasum -a 256 "$REPO_ROOT/requirements.txt" | awk '{print $1}')"
if [[ -f "$REQ_STAMP" && "$(cat "$REQ_STAMP")" == "$REQ_SHA" ]]; then
    substep "requirements already installed (stamp matches)"
else
    substep "pip install -r requirements.txt"
    # A cold build pulls several GB of wheels; flaky networks drop connections or
    # deliver partial downloads (DNS blips, CDN throttling). pip caches every
    # wheel that DID land, so re-running resumes rather than restarts. Retry the
    # whole install a few times with pip's own per-download retries bumped high.
    pip_ok=0
    for attempt in 1 2 3 4 5 6; do
        if "$PY_BIN" -m pip install -r "$REPO_ROOT/requirements.txt" \
            --no-warn-script-location --retries 10 --timeout 60; then
            pip_ok=1
            break
        fi
        substep "pip install attempt $attempt failed (network?); cached wheels kept, retrying in 8s"
        sleep 8
    done
    [[ "$pip_ok" == "1" ]] || die "pip install failed after 6 attempts (network); rerun the build"
    echo "$REQ_SHA" > "$REQ_STAMP"
fi
# pip never removes a package that requirements.txt dropped, and this runtime
# is cached across builds. Remove them, so the bundle holds what a fresh
# install holds (setup.sh prunes its venv with the same script).
substep "removing packages requirements.txt no longer needs"
"$PY_BIN" "$MACAPP_DIR/prune_packages.py" "$REPO_ROOT/requirements.txt" \
    || die "could not remove the packages requirements.txt no longer needs"

# ---------------------------------------------------------------------------
# Stage b2: Playwright browsers (Live Preview)
# ---------------------------------------------------------------------------
# server/preview drives chromium.launch(headless=True); on the pinned
# playwright this executes the chromium-headless-shell build, so `playwright
# install --only-shell chromium` installs that build (plus playwright's small
# ffmpeg) and not the full Chrome for Testing build, which nothing launches.
# That covers everything the preview needs, with zero downloads at app
# runtime. The versioned install dirs come from playwright's own dry-run, so a
# requirements.txt playwright bump automatically re-installs the matching
# browser build on the next run, and the prune below removes the rest.

log "[b2] Playwright browser (chromium headless shell, for Live Preview)"
PW_BROWSERS_DIR="$BUILD_DIR/pw-browsers"
mkdir -p "$PW_BROWSERS_DIR"
PW_EXPECTED_DIRS="$(PLAYWRIGHT_BROWSERS_PATH="$PW_BROWSERS_DIR" \
    "$PY_BIN" -m playwright install --dry-run --only-shell chromium \
    | sed -n 's/^[[:space:]]*Install location:[[:space:]]*//p')"
[[ -n "$PW_EXPECTED_DIRS" ]] \
    || die "playwright install --dry-run --only-shell chromium reported no install locations"

pw_dirs_complete() {
    local d
    while IFS= read -r d; do
        [[ -n "$d" && -f "$d/INSTALLATION_COMPLETE" ]] || return 1
    done <<< "$PW_EXPECTED_DIRS"
    return 0
}

if pw_dirs_complete; then
    substep "already installed: $(echo "$PW_EXPECTED_DIRS" | xargs -n1 basename | tr '\n' ' ')"
else
    substep "playwright install --only-shell chromium (into $PW_BROWSERS_DIR)"
    PLAYWRIGHT_BROWSERS_PATH="$PW_BROWSERS_DIR" "$PY_BIN" -m playwright install --only-shell chromium
    pw_dirs_complete || die "playwright browser install incomplete under $PW_BROWSERS_DIR"
fi

# Prune builds a previous playwright version (or an earlier full chromium
# install) left behind, so the bundle only ships what the pinned playwright
# actually launches.
for existing in "$PW_BROWSERS_DIR"/*/; do
    [[ -d "$existing" ]] || continue
    keep=0
    while IFS= read -r d; do
        [[ "${existing%/}" == "$d" ]] && keep=1
    done <<< "$PW_EXPECTED_DIRS"
    if [[ "$keep" == 0 ]]; then
        substep "pruning stale browser build: $(basename "$existing")"
        rm -rf "$existing"
    fi
done

# ---------------------------------------------------------------------------
# Stage c: llama-server
# ---------------------------------------------------------------------------

log "[c] llama-server ($LLAMA_TAG)"
LLAMA_DIR="$BUILD_DIR/llama"
LLAMA_BIN_DIR="$LLAMA_DIR/bin"
download "$LLAMA_URL" "$DL_DIR/$LLAMA_ASSET" "$LLAMA_SHA256"
# The stamp names the build in bin/ and the rule for which files it keeps, so
# a new pin (or a new rule) re-extracts instead of reusing the previous files.
LLAMA_STAMP="$LLAMA_TAG llama-server files only"
if [[ -x "$LLAMA_BIN_DIR/llama-server" && "$(cat "$LLAMA_DIR/.tag" 2>/dev/null)" == "$LLAMA_STAMP" ]]; then
    substep "already extracted: $LLAMA_BIN_DIR"
else
    rm -rf "$LLAMA_DIR"
    mkdir -p "$LLAMA_DIR/src" "$LLAMA_BIN_DIR"
    tar -xzf "$DL_DIR/$LLAMA_ASSET" -C "$LLAMA_DIR/src"
    # llama-server plus its dylibs/metallib travel together (@rpath-relative).
    # cp -RP keeps the versioned-symlink chains (libggml.dylib -> libggml.0.dylib
    # -> libggml.0.18.0.dylib) that the loader resolves; a plain -type f copy
    # drops them and llama-server fails at dyld time. The other tools'
    # libllama-*-impl.dylib files (bench, cli, quantize...) stay out:
    # llama-server links only its own (setup.sh keeps the same files).
    find "$LLAMA_DIR/src" \( -type f -o -type l \) \
        \( -name 'llama-server' -o -name 'libllama-server-impl.dylib' -o -name '*.metallib' \
           -o \( -name '*.dylib' ! -name '*-impl.dylib' \) \) \
        -exec cp -RP {} "$LLAMA_BIN_DIR/" \;
    [[ -f "$LLAMA_BIN_DIR/llama-server" ]] \
        || die "llama-server not found inside $LLAMA_ASSET"
    chmod +x "$LLAMA_BIN_DIR/llama-server"
    rm -rf "$LLAMA_DIR/src"
    echo "$LLAMA_STAMP" > "$LLAMA_DIR/.tag"
fi

# ---------------------------------------------------------------------------
# Stage d: ffmpeg (static arm64 release build)
# ---------------------------------------------------------------------------

log "[d] ffmpeg ($FFMPEG_BUILD_ID)"
FFMPEG_DIR="$BUILD_DIR/ffmpeg"
# The stamp names the build, so a new pin unzips again instead of reusing the
# previous binaries.
if [[ "$(cat "$FFMPEG_DIR/.tag" 2>/dev/null)" != "$FFMPEG_BUILD_ID" ]]; then
    rm -rf "$FFMPEG_DIR"
fi
mkdir -p "$FFMPEG_DIR"
download "$FFMPEG_ZIP_URL" "$DL_DIR/ffmpeg-$FFMPEG_BUILD_ID.zip" "$FFMPEG_ZIP_SHA256"
if [[ ! -x "$FFMPEG_DIR/ffmpeg" ]]; then
    unzip -o -q "$DL_DIR/ffmpeg-$FFMPEG_BUILD_ID.zip" -d "$FFMPEG_DIR"
    [[ -f "$FFMPEG_DIR/ffmpeg" ]] || die "ffmpeg missing after unzip"
    chmod +x "$FFMPEG_DIR/ffmpeg"
fi
file "$FFMPEG_DIR/ffmpeg" | grep -q 'Mach-O.*arm64' \
    || die "ffmpeg is not an arm64 Mach-O binary"
"$FFMPEG_DIR/ffmpeg" -version >/dev/null 2>&1 \
    || die "ffmpeg failed to run (ffmpeg -version)"
substep "ffmpeg ok ($("$FFMPEG_DIR/ffmpeg" -version 2>/dev/null | head -1 | cut -d' ' -f1-3))"
echo "$FFMPEG_BUILD_ID" > "$FFMPEG_DIR/.tag"

# ---------------------------------------------------------------------------
# Stage e: node (bin/node only)
# ---------------------------------------------------------------------------

log "[e] node ($NODE_VERSION)"
NODE_DIR="$BUILD_DIR/node"
download "$NODE_URL" "$DL_DIR/$NODE_TARBALL" "$NODE_SHA256"
# The stamp names the version, so a new .nvmrc pin re-extracts instead of
# reusing the previous node.
if [[ -x "$NODE_DIR/node" && "$(cat "$NODE_DIR/.tag" 2>/dev/null)" == "$NODE_VERSION" ]]; then
    substep "already extracted: $NODE_DIR/node"
else
    rm -rf "$NODE_DIR"
    mkdir -p "$NODE_DIR"
    tar -xzf "$DL_DIR/$NODE_TARBALL" -C "$NODE_DIR" --strip-components=2 \
        "node-${NODE_VERSION}-darwin-arm64/bin/node"
    [[ -x "$NODE_DIR/node" ]] || die "node missing after extraction"
    echo "$NODE_VERSION" > "$NODE_DIR/.tag"
fi

# ---------------------------------------------------------------------------
# Stage f: assemble the .app bundle
# ---------------------------------------------------------------------------

log "[f] Assembling $APP_DIR"

# f.0: compile the Swift shell (fast; always rebuild for freshness).
bash "$MACAPP_DIR/shell/build_shell.sh"

rm -rf "$APP_DIR"
mkdir -p "$CONTENTS_DIR/MacOS" "$RES_DIR/bin"

# f.1: Info.plist from the template. The About window shows the commit and
# its date; outside a git checkout both stay empty and the window leaves
# them out.
COMMIT="$(git -C "$REPO_ROOT" rev-parse --short=8 HEAD 2>/dev/null || true)"
COMMIT_DATE="$(git -C "$REPO_ROOT" log -1 --format=%cs 2>/dev/null || true)"
sed -e "s|@@BUNDLE_ID@@|$BUNDLE_ID|g" -e "s|@@VERSION@@|$VERSION|g" \
    -e "s|@@COMMIT@@|$COMMIT|g" -e "s|@@COMMIT_DATE@@|$COMMIT_DATE|g" \
    "$MACAPP_DIR/Info.plist" > "$CONTENTS_DIR/Info.plist"
plutil -lint -s "$CONTENTS_DIR/Info.plist" || die "generated Info.plist is invalid"

# f.2: shell binary.
cp "$BUILD_DIR/shell/WhisperStudio" "$CONTENTS_DIR/MacOS/WhisperStudio"

# f.3: app icon (macapp/icon/AppIcon.icns, built from icon.svg: the "W."
# monogram on deep indigo).
[[ -f "$MACAPP_DIR/icon/AppIcon.icns" ]] || die "macapp/icon/AppIcon.icns missing"
cp "$MACAPP_DIR/icon/AppIcon.icns" "$RES_DIR/AppIcon.icns"

# f.4: Python runtime. Bytecode caches are excluded: the shell redirects
# runtime .pyc writes to WHISPER_HOME via PYTHONPYCACHEPREFIX (a post-signing
# write inside Resources/ would break the bundle seal), and with that prefix
# set Python ignores in-tree __pycache__ anyway, they'd be dead weight.
# Also left out, because nothing in the app uses them at run time:
#   - the packages' own test folders (tests/ and test/ directories, which only
#     site-packages has; a module file named tests.py, such as jinja2's,
#     stays; two folders of type stubs named test, which the code editor's
#     Python completion reads, are kept). The patterns avoid "**", which
#     macOS's openrsync does not match;
#   - C and C++ headers (python/include, torch/include, mlx/include): the app
#     builds no extension and calls no torch.compile;
#   - torch's protoc compiler;
#   - pytest, a test-only pin in requirements.txt (with its iniconfig).
substep "copying python runtime"
rsync -a --delete --exclude '__pycache__/' --exclude '*.pyc' \
    --include 'django-stubs/django-stubs/test/' --include 'braintree/braintree/test/' \
    --exclude 'tests/' --exclude 'test/' \
    --exclude '/include/' \
    --exclude 'site-packages/torch/include/' --exclude 'site-packages/mlx/include/' \
    --exclude 'site-packages/torch/bin/protoc*' \
    --exclude 'site-packages/pytest/' --exclude 'site-packages/_pytest/' \
    --exclude 'site-packages/pytest-*.dist-info/' --exclude 'site-packages/py.py' \
    --exclude 'site-packages/iniconfig/' --exclude 'site-packages/iniconfig-*.dist-info/' \
    --exclude '/bin/pytest' --exclude '/bin/py.test' \
    "$PY_DIR/" "$RES_DIR/python/"
rm -f "$RES_DIR/python/.requirements.sha256"
# Playwright ships its own node to run its driver. The bundle already has
# bin/node, and the shell points PLAYWRIGHT_NODEJS_PATH at it, so the second
# copy stays out.
rm -f "$RES_DIR"/python/lib/python3*/site-packages/playwright/driver/node
# magika (markitdown's file-type detector) installs a 27 MB command-line
# binary next to the interpreter. markitdown uses the Python package and its
# onnx model, never this binary.
rm -f "$RES_DIR/python/bin/magika"

# f.4b: Playwright browsers for Live Preview. The shell points the backend at
# this directory via PLAYWRIGHT_BROWSERS_PATH, so the preview feature works
# with zero runtime downloads.
substep "copying playwright browsers (pw-browsers)"
rsync -a --delete "$PW_BROWSERS_DIR/" "$RES_DIR/pw-browsers/"

# f.5: backend tree. The frontend's source maps (static/dist/**/*.map) stay
# out: only a debugger reads them, and a source checkout keeps them.
substep "copying backend (server/, static/, skills/, plugins/, docs/, configs)"
mkdir -p "$RES_DIR/backend"
rsync -a --delete \
    --exclude '__pycache__/' \
    --exclude '*.pyc' \
    --exclude '*.map' \
    --exclude '.git' \
    --exclude 'tests/' \
    --exclude 'venv/' \
    --exclude 'node_modules' \
    --exclude 'models/' \
    --exclude 'storage/' \
    --exclude 'data/' \
    "$REPO_ROOT/server" \
    "$REPO_ROOT/static" \
    "$REPO_ROOT/skills" \
    "$REPO_ROOT/plugins" \
    "$REPO_ROOT/docs" \
    "$RES_DIR/backend/"
cp "$REPO_ROOT/config.example.json" \
   "$REPO_ROOT/pricing.example.json" \
   "$RES_DIR/backend/"
# The shipped global rules file only: in a dev checkout rules/ also holds the
# developer's own project folders (gitignored), which must never ship.
mkdir -p "$RES_DIR/backend/rules/global"
cp "$REPO_ROOT/rules/global/rules.md" "$RES_DIR/backend/rules/global/"

# The app's own JS/TS code tools (ESLint and its default config, Prettier, the
# TypeScript language server), installed from code-tools/package-lock.json
# exactly as setup.sh installs them, next to the backend so the server finds
# them at <backend>/code-tools (server/code_tools/commands.py). Pure
# JavaScript, run with bin/node. Reinstalled only when the lock file changes.
substep "code tools (ESLint, Prettier, TypeScript language server)"
command -v npm >/dev/null || die "npm not found (needed to install code-tools/)"
CODE_TOOLS_BUILD="$BUILD_DIR/code-tools"
CODE_TOOLS_SHA="$(shasum -a 256 "$REPO_ROOT/code-tools/package-lock.json" | awk '{print $1}')"
if [[ "$(cat "$CODE_TOOLS_BUILD/.tag" 2>/dev/null)" != "$CODE_TOOLS_SHA" ]]; then
    rm -rf "$CODE_TOOLS_BUILD"
    mkdir -p "$CODE_TOOLS_BUILD"
    cp "$REPO_ROOT/code-tools/package.json" "$REPO_ROOT/code-tools/package-lock.json" \
       "$CODE_TOOLS_BUILD/"
    (cd "$CODE_TOOLS_BUILD" && npm ci --omit=dev --ignore-scripts --no-audit --no-fund) \
        || die "npm ci failed for code-tools/"
    echo "$CODE_TOOLS_SHA" > "$CODE_TOOLS_BUILD/.tag"
fi
for entry in eslint/bin/eslint.js prettier/bin/prettier.cjs typescript-language-server/lib/cli.mjs; do
    [[ -f "$CODE_TOOLS_BUILD/node_modules/$entry" ]] || die "code-tools: $entry missing after npm ci"
done
mkdir -p "$RES_DIR/backend/code-tools"
rsync -a --delete "$CODE_TOOLS_BUILD/node_modules" "$RES_DIR/backend/code-tools/"
cp "$REPO_ROOT/code-tools/package.json" "$REPO_ROOT/code-tools/eslint.config.mjs" \
   "$RES_DIR/backend/code-tools/"

# Always-on speech models (language ID + speaker encoder, ~170MB): shipped
# inside the bundle and seeded into the user's models dir on first launch
# (server/main.py::_seed_bundled_models), so transcription needs no download.
# Cached in build-app/downloads like every other stage; fetched with the
# bundled interpreter, whose pinned huggingface_hub stage b installed.
# A cached folder is reused only when it has every file the model loads
# (server/infrastructure/speech_snapshots.py, the check the app's loaders
# use): a download that stopped early leaves the YAML and no weights. A copy
# that is still incomplete after the download stops the build here.
substep "bundled speech models (language ID + speaker encoder)"
BUNDLED_MODELS_CACHE="$BUILD_DIR/downloads/bundled-models"
mkdir -p "$BUNDLED_MODELS_CACHE"
PYTHONPATH="$REPO_ROOT" "$PY_BIN" - "$BUNDLED_MODELS_CACHE" <<'PYEOF'
import os
import sys

from server.infrastructure.speech_snapshots import IncompleteSnapshot, ensure_snapshot, missing_files

cache = sys.argv[1]
for repo, dirname in (
    ("speechbrain/lang-id-voxlingua107-ecapa", "lang-id-voxlingua107-ecapa"),
    ("speechbrain/spkrec-ecapa-voxceleb", "spkrec-ecapa-voxceleb"),
):
    dest = os.path.join(cache, dirname)
    if missing_files(dest):
        print(f"    downloading {repo} ...")
    try:
        ensure_snapshot(repo, dest)
    except IncompleteSnapshot as e:
        sys.exit(f"    {e}")
print("    bundled speech models cached")
PYEOF
mkdir -p "$RES_DIR/backend/models-bundled"
rsync -a --delete "$BUNDLED_MODELS_CACHE/" "$RES_DIR/backend/models-bundled/"

# ReDimNet2 (the default speaker encoder) comes through torch.hub rather than
# a Hub snapshot, so it is fetched with the bundled interpreter into its own
# staging home and copied next to the snapshots as models-bundled/torch-hub;
# server/main.py::_seed_bundled_models seeds it on first launch like the rest.
# It is the default speaker encoder and always ships: a build that cannot fetch
# it stops here rather than packaging an app that downloads it on first use.
substep "bundled speaker encoder (ReDimNet2 via torch.hub)"
REDIMNET_HOME="$BUILD_DIR/downloads/redimnet-home"
mkdir -p "$REDIMNET_HOME"
if WHISPER_USER_DIR="$REDIMNET_HOME" PYTHONPATH="$REPO_ROOT" "$PY_BIN" - <<'PYEOF'
from server.diarization.embedder import _ensure_redimnet_files

_ensure_redimnet_files()
print("    ReDimNet2 cached")
PYEOF
then
    mkdir -p "$RES_DIR/backend/models-bundled/torch-hub"
    rsync -a --delete "$REDIMNET_HOME/models/torch-hub/" "$RES_DIR/backend/models-bundled/torch-hub/"
else
    die "could not fetch ReDimNet2 (the default speaker encoder); check the network and rerun"
fi

# f.6: helper binaries. node also runs the JS/TS code tools: a project's own
# ESLint and Prettier, else the bundled code-tools/ above, and the TypeScript
# language server (server/code_tools; setup.sh parity: nodeenv puts node in
# the venv).
substep "copying bin/ (llama-server + dylibs/metallib, ffmpeg, node)"
# -RP keeps the dylib symlinks as links: a plain cp follows them and ships each
# library three times.
cp -RP "$LLAMA_BIN_DIR"/ "$RES_DIR/bin/"
cp "$FFMPEG_DIR/ffmpeg" "$NODE_DIR/node" "$RES_DIR/bin/"
chmod +x "$RES_DIR/bin/llama-server" "$RES_DIR/bin/ffmpeg" "$RES_DIR/bin/node"

# ruff and rg on the app's PATH (Resources/bin is prepended to it), so a
# `ruff check` or an `rg` search the assistant runs in its shell finds the same
# bundled copies the app uses (setup.sh parity: the venv's bin/, with ruff and
# rg, is on PATH in a source install). A relative link keeps one copy of each
# binary, signed in place under python/bin by the loop below.
for tool in ruff rg; do
    substep "linking bin/$tool to the bundled python/bin/$tool"
    [[ -x "$RES_DIR/python/bin/$tool" ]] \
        || die "python/bin/$tool missing from the bundled runtime (requirements.txt pins it)"
    ln -s "../python/bin/$tool" "$RES_DIR/bin/$tool"
done

# ---------------------------------------------------------------------------
# Stage g: code signing
# ---------------------------------------------------------------------------

log "[g] Signing (identity: $SIGN_IDENTITY)"
SIGN_ARGS=(--force --sign "$SIGN_IDENTITY")
if [[ "$SIGN_IDENTITY" != "-" ]]; then
    # Hardened runtime + timestamp + entitlements only make sense with a real
    # identity; combining --options runtime with ad-hoc signing breaks launch.
    SIGN_ARGS+=(--options runtime --timestamp
                --entitlements "$MACAPP_DIR/entitlements.plist")
fi

substep "signing Mach-O files under Resources/ (this can take a while)"
SIGNED=0
while IFS= read -r -d '' f; do
    if is_macho "$f"; then
        codesign_retry "${SIGN_ARGS[@]}" "$f" || die "signing failed: $f"
        SIGNED=$((SIGNED + 1))
    fi
done < <(find "$RES_DIR" -type f -print0)
substep "signed $SIGNED Mach-O files"

substep "signing main executable"
codesign_retry "${SIGN_ARGS[@]}" "$CONTENTS_DIR/MacOS/WhisperStudio" \
    || die "signing the main executable failed"

substep "signing app bundle"
codesign_retry "${SIGN_ARGS[@]}" "$APP_DIR" || die "signing the app bundle failed"

codesign --verify --deep --strict "$APP_DIR" || die "codesign verification failed"

log "Done: $APP_DIR"
substep "launch:      open \"$APP_DIR\""
substep "backend log: ~/Library/Application Support/WhisperStudio/logs/backend.log"
substep "make a DMG:  bash macapp/make_dmg.sh"
