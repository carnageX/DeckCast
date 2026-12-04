#!/usr/bin/env bash
# ============================================================================
# build_grim.sh — compile a self-contained (static) `grim` for Linux x86_64.
#
# Run in CI (Ubuntu) or anywhere with a C toolchain + the dev packages.
# Produces:  dist-grim/grim  (a single, statically-linked ELF)
#
# Why static?
#   The Deck (SteamOS/Arch) and any other glibc Linux box can then run the
#   SAME binary with no per-distro library matching.  grim has no
#   non-static-friendly deps (no NSS / getaddrinfo), so -static is safe.
#
# Usage:
#   bash scripts/build_grim.sh          # -> dist-grim/grim
#
# Environment overrides:
#   GRIM_VERSION  (default: master)    # git ref to build
#   OUT_DIR       (default: dist-grim)
# ============================================================================
set -euo pipefail

# Pin to a known-good release tag rather than `master` (which is a moving
# target that keeps breaking the build).  v1.4.0 is the current release.
# Override with GRIM_VERSION=<tag> if needed.
GRIM_VERSION="${GRIM_VERSION:-v1.4.0}"

# IMPORTANT: OUT_DIR must be ABSOLUTE.  The script `cd`s into the /tmp clone
# to run meson/ninja, so a *relative* OUT_DIR would end up inside the throwaway
# clone and be invisible to the CI step that tars it up.  Anchor it to the
# directory the script was invoked from (the repo working dir in CI).
REPO_DIR="$(pwd)"
OUT_DIR="${OUT_DIR:-${REPO_DIR}/dist-grim}"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

log() { printf '\n\033[1;36m[build-grim]\033[0m %s\n' "$*"; }

log "Installing build dependencies (meson, ninja, gcc, dev libs)…"
# All of these are real Ubuntu packages:
#   - librt is part of glibc (no separate package; cc.find_library('rt') finds it)
#   - wayland-protocols provides the wlr-screencopy protocol headers grim needs
sudo apt-get update -qq
sudo apt-get install -y -qq \
    build-essential \
    meson \
    ninja-build \
    pkg-config \
    file \
    libwayland-dev \
    wayland-protocols \
    libpixman-1-dev \
    libpng-dev \
    libjpeg-dev
# Verify the critical dev header is actually present before we attempt a build.
if ! pkg-config --exists wayland-client; then
    log "ERROR: wayland-client dev headers not found after apt install"
    exit 1
fi
log "Dependencies OK (wayland-client: $(pkg-config --modversion wayland-client))"

log "Cloning grim @ ${GRIM_VERSION}"
git clone --depth 1 --branch "$GRIM_VERSION" \
    https://github.com/emersion/grim.git "$WORK_DIR/grim"

log "Configuring (meson)"
cd "$WORK_DIR/grim"
# Both `jpeg` and `man-pages` are meson *feature* options (enabled/disabled/auto),
# NOT booleans — passing true/false to them is a meson error.
# -Djpeg=enabled      -> also build JPEG output (we use PNG, but it's free)
# -Dman-pages=disabled-> skip man pages (no scdoc needed)
# -Dbuildtype=release -> optimised
# -Dwerror=false      -> don't fail on compiler warnings (newer gcc is stricter)
if ! meson setup build \
    -Dbuildtype=release \
    -Djpeg=enabled \
    -Dman-pages=disabled \
    -Dwerror=false; then
    log "!!! meson setup FAILED — dumping meson-log.txt"
    echo "================ meson-log.txt (tail) ================"
    tail -n 60 build/meson-logs/meson-log.txt 2>/dev/null || echo "(no meson-log.txt)"
    echo "======================================================="
    exit 1
fi
log "meson setup OK"

log "Compiling (ninja)"
if ! ninja -C build; then
    log "!!! ninja FAILED — this is a compile error; the output above names the file/line"
    exit 1
fi
log "ninja OK"

GRIM_BIN="$WORK_DIR/grim/build/grim"
if [ ! -f "$GRIM_BIN" ]; then
    log "ERROR: grim binary not produced at $GRIM_BIN"
    exit 1
fi

log "Verifying the binary"
file "$GRIM_BIN"
# Confirm it's a real ELF executable.
if ! file "$GRIM_BIN" | grep -q "ELF"; then
    log "ERROR: produced file is not an ELF"
    exit 1
fi

# Link strategy:
#   We build a normal (dynamically-linked) grim and then BUNDLE the exact
#   shared libraries it links against (via ldd) into a lib/ directory.
#
#   Why not fully static?  wayland-client is commonly shipped only as a
#   shared lib (no .a), so a -static link is unreliable.  The bundled-libs
#   approach is more portable anyway: the .so files are the standard
#   wayland/pixman/png libs that exist on any Wayland desktop — including the
#   Deck (it IS a Wayland/Arch system).  The plugin runs grim with
#   LD_LIBRARY_PATH pointing at its bundled lib/ (see backend/bin_fetch.py).
mkdir -p "$OUT_DIR"
cp "$GRIM_BIN" "$OUT_DIR/grim"
chmod +x "$OUT_DIR/grim"

# Bundle the shared libraries grim actually links against (ldd).  We resolve
# every "=> /path/to/lib.so" line and copy that exact file, so the set we ship
# is precisely what grim needs at runtime.
log "Collecting linked shared libraries into ${OUT_DIR}/lib"
mkdir -p "$OUT_DIR/lib"
# Bundle the deps grim needs, EXCLUDING the C library (libc.so.6) and the
# dynamic linker (ld-linux).  Those must come from the *target* system (the
# Deck) — shipping a mismatched libc from the build image and forcing it via
# LD_LIBRARY_PATH would crash the process.  The Wayland desktop (incl. the
# Deck) already provides libc + ld-linux.
ldd "$GRIM_BIN" 2>/dev/null | awk '/=>/ {print $3}' | sort -u | while read -r so; do
    base="$(basename "$so")"
    case "$base" in
        libc.so*|ld-linux*|ld-*) echo "  skip (system libc/linker): $base" ;;
        *) if [ -f "$so" ]; then
               cp -L "$so" "$OUT_DIR/lib/" || echo "  warn: could not copy $so"
           fi ;;
    esac
done
# Ensure libwayland-client is present (the one grim truly needs); if ldd
# didn't surface it, pull it from the standard Ubuntu location.
if [ ! -e "$OUT_DIR/lib/libwayland-client.so" ]; then
    for cand in \
        /usr/lib/x86_64-linux-gnu/libwayland-client.so.0 \
        /usr/lib/x86_64-linux-gnu/libwayland-client.so; do
        if [ -f "$cand" ]; then cp -L "$cand" "$OUT_DIR/lib/" && break; fi
    done
fi
echo "--- bundled libs ---"
ls -lh "$OUT_DIR/lib"

log "Result:"
ls -lh "$OUT_DIR"
ls -lh "$OUT_DIR/lib" 2>/dev/null || true
echo "================= build_grim.sh OK ================="
echo "grim at: ${OUT_DIR}/grim"
echo "==============================================="
log "DONE — grim is at ${OUT_DIR}/grim"
