#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# UUI-Python — Linux Build via manylinux2014 Docker Container
# Run this on your build host. It launches a manylinux2014_x86_64 container
# (CentOS 7 base, glibc 2.17) and builds uui_py inside it, so the resulting
# binary's glibc floor is guaranteed by the container, not the host - this is
# what makes the output binary run on old/minimal live-Linux environments
# whose glibc is much older than whatever the build host happens to have.
# Requirements: docker
# Usage: bash build-manylinux2014.sh
# ─────────────────────────────────────────────────────────────────────────────
set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE}")" && pwd)"
IMAGE="quay.io/pypa/manylinux2014_x86_64"

if ! command -v docker &>/dev/null; then
    echo "ERROR: docker is required but not found on this host."
    echo "Install it first: https://docs.docker.com/engine/install/ubuntu/"
    exit 1
fi

if [ ! -f "$SCRIPT_DIR/uui_py.py" ]; then
    echo "ERROR: uui_py.py not found in $SCRIPT_DIR"
    exit 1
fi

# Download the latest official Ventoy tarball into UUI4Linux/ (older ones are removed).
# Offline it keeps what is already there; UUI_SKIP_VENTOY_FETCH=1 skips it.
if [ -f "$SCRIPT_DIR/fetch_ventoy.py" ] && command -v python3 >/dev/null 2>&1; then
    echo "Checking for the latest Ventoy..."
    python3 "$SCRIPT_DIR/fetch_ventoy.py" --linux || true
fi
if [ ! -f "$SCRIPT_DIR/build-manylinux2014-inner.sh" ]; then
    echo "ERROR: build-manylinux2014-inner.sh not found in $SCRIPT_DIR"
    exit 1
fi

echo "Pulling $IMAGE (CentOS 7 / glibc 2.17)..."
docker pull "$IMAGE"

# Clean host-side leftovers from previous legacy runs before mounting in.
# .pybuild-manylinux/ is deliberately NOT included here - it's the custom
# OpenSSL/Tcl-Tk/Python build cache (see build-manylinux2014-inner.sh's Step 2),
# and rebuilding all three from source takes real time. It is separate from
# .pybuild/ (build-onefile.sh's cache) because Tcl bakes in its build path, which
# is /io in here. Only the legacy artifacts are removed from build/ and dist/, so
# running this never deletes the normal build's uui_py-<version> output.
rm -rf "$SCRIPT_DIR/.venv-manylinux" "$SCRIPT_DIR/.docker-home" "$SCRIPT_DIR/.build_staging" \
       "$SCRIPT_DIR"/build/uui_py-*-legacy "$SCRIPT_DIR"/dist/uui_py-*-legacy* \
       "$SCRIPT_DIR"/uui_py-*-legacy.spec

# Runs as root inside the container now (rather than -u $(id -u):$(id -g))
# because Step 2 in build-manylinux2014-inner.sh needs `yum install` for
# the X11/Xft/fontconfig/freetype dev headers a from-source, Xft-enabled
# Tcl/Tk build requires - yum needs root. HOST_UID/HOST_GID are passed
# through so the inner script can chown everything it creates in the
# mounted /io volume back to you at the end - otherwise .pybuild-manylinux/, .venv-manylinux/,
# build/, and dist/ would all end up root-owned on the host, since they're
# written into a bind-mounted directory rather than the container's own
# filesystem.
echo "Building inside $IMAGE as root (for yum install), UID $(id -u):$(id -g) on host..."
docker run --rm \
    -v "$SCRIPT_DIR":/io \
    -w /io \
    -e HOME=/io/.docker-home \
    -e HOST_UID="$(id -u)" \
    -e HOST_GID="$(id -g)" \
    "$IMAGE" \
    bash /io/build-manylinux2014-inner.sh

# .docker-home is only scratch space for uv's cache/install — safe to remove
rm -rf "$SCRIPT_DIR/.docker-home"

# Same version extraction as build-manylinux2014-inner.sh, just done here on
# the host so this script can report the correct (versioned) output path.
APP_VER=$(sed -n 's/^VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$SCRIPT_DIR/uui_py.py" | head -n1)
OUTPUT="$SCRIPT_DIR/dist/uui_py-${APP_VER}-legacy"
ARCHIVE="$SCRIPT_DIR/dist/uui_py-${APP_VER}-legacy-linux-x86_64.tar.xz"
if [ -f "$OUTPUT" ]; then
    SIZE=$(du -h "$OUTPUT" | cut -f1)
    echo ""
    echo "Built: $OUTPUT ($SIZE)"
    if [ -f "$ARCHIVE" ]; then
        ARCHIVE_SIZE=$(du -h "$ARCHIVE" | cut -f1)
        echo "Done: $ARCHIVE ($ARCHIVE_SIZE, was $SIZE uncompressed)"
        echo "Share the .tar.xz - it was already compressed inside the container"
        echo "(see build-manylinux2014-inner.sh)."
    else
        echo "WARNING: no .tar.xz was produced inside the container - share $OUTPUT directly instead."
    fi
    echo ""
    echo "Run: sudo ./dist/uui_py-${APP_VER}-legacy"
else
    echo ""
    echo "ERROR: Build failed — standalone binary was not created."
    exit 1
fi
