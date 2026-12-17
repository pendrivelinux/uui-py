#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# Runs INSIDE the manylinux2014_x86_64 container. Not meant to be run directly
# on a host — invoked by build-manylinux2014.sh via `docker run`.
# ─────────────────────────────────────────────────────────────────────────────
set -e
SCRIPT_DIR="/io"
mkdir -p "$HOME"

if [ ! -f "$SCRIPT_DIR/uui_py.py" ]; then
    echo "ERROR: uui_py.py not found in $SCRIPT_DIR"
    exit 1
fi

if [ ! -d "$SCRIPT_DIR/uui_engine" ]; then
    echo "ERROR: uui_engine/ package not found in $SCRIPT_DIR"
    exit 1
fi

# Pull the single source of truth for the version string straight out of
# uui_py.py (VERSION = "x.y.z.w") so the binary's filename can never drift
# out of sync with the version the running app reports.
APP_VER=$(sed -n 's/^VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$SCRIPT_DIR/uui_py.py" | head -n1)
if [ -z "$APP_VER" ]; then
    echo "ERROR: could not read VERSION from $SCRIPT_DIR/uui_py.py"
    exit 1
fi
echo "Detected VERSION: $APP_VER"
# The legacy (old-glibc) binary is named uui_py-<version>-legacy so it can sit in
# dist/ next to the normal uui_py-<version> from build-onefile.sh without clobbering it.
APP_NAME="uui_py-${APP_VER}-legacy"

if [ ! -f "$SCRIPT_DIR/distros.json" ]; then
    echo "ERROR: distros.json not found - the app has no distro catalog without it."
    exit 1
fi

echo "Container glibc: $(ldd --version | head -n1)"

# Ensure host-side outputs (.pybuild-manylinux/.venv-manylinux/build/dist, all written into this
# bind-mounted /io directory) end up owned by the invoking host user, not
# root - this script now runs as root inside the container (see the matching
# comment in build-manylinux2014.sh) specifically so Step 2 below can yum
# install the Xft/X11 dev headers, which the previous non-root, managed-
# Python-only setup never needed.
_chown_outputs_to_host() {
    if [ -n "${HOST_UID:-}" ] && [ -n "${HOST_GID:-}" ]; then
        chown -R "$HOST_UID:$HOST_GID" "$SCRIPT_DIR" 2>/dev/null || true
    fi
}
trap _chown_outputs_to_host EXIT

echo "Step 1: Installing uv via official installer (no host pip/apt dependency)..."
if ! command -v uv &>/dev/null; then
    if ! command -v curl &>/dev/null; then
        echo "ERROR: curl not found in manylinux2014 image — cannot install uv."
        exit 1
    fi
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
echo "  uv version: $(uv --version)"

echo "Step 2: Building OpenSSL, then Tcl/Tk 8.6.14 with Xft, then Python 3.11.9 against both..."
# The actual cause of the blurry/blocky font rendering: `uv venv --python
# 3.11 --python-preference only-managed` pulls a portable, pre-built
# CPython whose bundled Tcl/Tk was never compiled with Xft support -
# Tkinter then falls back to the old core-X11 bitmap font path (no
# antialiasing, no subpixel hinting) instead of freetype/fontconfig-
# backed rendering. Building our own Tcl/Tk from source, with the X11/Xft/
# fontconfig/freetype -devel headers installed first so its ./configure
# actually detects and enables Xft, fixes this at the root rather than
# trying to patch font rendering after the fact.
#
# OpenSSL is built from source too, for an unrelated but real reason: with
# no --with-openssl pin, Python's ./configure finds *some* OpenSSL already
# present in the manylinux2014 image (these images bundle a modern OpenSSL
# internally for building wheels) and links _ssl/_hashlib against it -
# libssl.so.3, which isn't a standard CentOS 7 system library (CentOS 7's
# own OpenSSL is 1.0.2, i.e. libssl.so.10) and lives somewhere PyInstaller's
# dependency scan doesn't pick up, so it never gets bundled into the
# onefile binary. Result: "ImportError: libssl.so.3: cannot open shared
# object file" on any host machine that doesn't already happen to have
# that exact library - runs fine inside the container, breaks the moment
# it leaves it. Building OpenSSL ourselves and pointing Python at it
# explicitly via --with-openssl removes that ambient/incidental dependency
# entirely, same rationale as Tcl/Tk.
OPENSSL_VER="3.0.15"
TCLTK_VER="8.6.14"
PY_SRC_VERSION="3.11.9"
# Its own folder, NOT the .pybuild/ that build-onefile.sh uses: Tcl bakes the
# configure prefix into libtcl, and in here this folder is mounted at /io, so a
# toolchain built here is only valid here. Sharing one folder made each script
# reject or break on the other's build (Tcl: "Can't find a usable init.tcl").
BUILD_DIR="$SCRIPT_DIR/.pybuild-manylinux"
PREFIX="$BUILD_DIR/opt"
CUSTOM_PY="$PREFIX/py/bin/python3.11"

NEED_BUILD=1
if [ -x "$CUSTOM_PY" ]; then
    if LD_LIBRARY_PATH="$PREFIX/lib:$PREFIX/py/lib:$LD_LIBRARY_PATH" "$CUSTOM_PY" -c "
import tkinter, subprocess, ssl
tkinter.Tcl()
so = __import__('_tkinter').__file__
out = subprocess.run(['ldd', so], capture_output=True, text=True).stdout
assert 'libXft.so' in out, 'cached build has no Xft linkage'
ssl_so = ssl._ssl.__file__
ssl_out = subprocess.run(['ldd', ssl_so], capture_output=True, text=True).stdout
assert '$PREFIX/lib' in ssl_out, 'cached _ssl is not linked against our own OpenSSL build'
baked = tkinter.Tcl().eval('::tcl::pkgconfig get libdir,runtime')
assert baked == '$PREFIX/lib', 'cached Tcl was configured for ' + baked
" &>/dev/null; then
        echo "  Cache hit: $CUSTOM_PY already built with a working Xft-enabled Tk - skipping rebuild."
        NEED_BUILD=0
    else
        echo "  Cached build in .pybuild-manylinux/ exists but failed verification - rebuilding from scratch."
        rm -rf "$PREFIX" "$SCRIPT_DIR/.venv-manylinux"
    fi
fi

if [ "$NEED_BUILD" -eq 1 ]; then
    echo "  Installing build dependencies via yum (CentOS 7 base)..."
    # NOTE: package names verified against the manylinux2014 image's CentOS
    # 7 / EPL repos as of this script's writing - if any of these have been
    # renamed/split in a newer manylinux2014 image revision, `yum install`
    # will fail loudly on the missing name rather than silently skip it.
    # perl/perl-core: needed by OpenSSL's Configure and `make install_sw`
    # (uses File::Copy, File::Compare, IPC::Cmd etc.) - CentOS 7's base
    # perl doesn't always include these as separate modules.
    yum install -y \
        perl perl-core \
        openssl-devel zlib-devel bzip2-devel readline-devel sqlite-devel \
        libffi-devel xz-devel ncurses-devel gdbm-devel libuuid-devel \
        libX11-devel libXext-devel libXScrnSaver-devel libXft-devel \
        fontconfig-devel freetype-devel wget

    mkdir -p "$BUILD_DIR" "$PREFIX"
    cd "$BUILD_DIR"

    echo "  Fetching OpenSSL $OPENSSL_VER source..."
    [ -f "openssl.tar.gz" ] || wget -q "https://github.com/openssl/openssl/archive/refs/tags/openssl-${OPENSSL_VER}.tar.gz" -O openssl.tar.gz
    rm -rf "openssl-openssl-${OPENSSL_VER}"
    tar xzf openssl.tar.gz

    echo "  Building OpenSSL $OPENSSL_VER..."
    SSL_LOG="$BUILD_DIR/openssl_build.log"
    (
        cd "openssl-openssl-${OPENSSL_VER}"
        ./config --prefix="$PREFIX" --openssldir="$PREFIX/ssl" shared
        make -j"$(nproc)"
        # install_sw (not plain "install"): skips man pages/docs, which is
        # all we need here and avoids some manylinux2014-image doc-tooling
        # gaps that plain "install" can hit.
        make install_sw
    ) >"$SSL_LOG" 2>&1
    if [ ! -f "$PREFIX/lib/libssl.so" ] && [ ! -f "$PREFIX/lib64/libssl.so" ]; then
        echo "ERROR: OpenSSL build failed. Log: $SSL_LOG"
        tail -30 "$SSL_LOG"
        exit 1
    fi
    # OpenSSL's own build sometimes installs to lib64/ rather than lib/
    # depending on the detected target - normalize so later steps (Tcl/Tk/
    # Python configure, LD_LIBRARY_PATH, PyInstaller) only ever need to look
    # in one place.
    if [ -d "$PREFIX/lib64" ] && [ ! -d "$PREFIX/lib" ]; then
        mv "$PREFIX/lib64" "$PREFIX/lib"
    elif [ -d "$PREFIX/lib64" ]; then
        cp -an "$PREFIX/lib64/." "$PREFIX/lib/" 2>/dev/null || true
    fi
    echo "  Build complete: $PREFIX/lib/libssl.so"

    echo "  Fetching Tcl/Tk $TCLTK_VER source..."
    [ -f "tcl.tar.gz" ] || wget -q "https://github.com/tcltk/tcl/archive/refs/tags/core-${TCLTK_VER//./-}.tar.gz" -O tcl.tar.gz
    [ -f "tk.tar.gz" ]  || wget -q "https://github.com/tcltk/tk/archive/refs/tags/core-${TCLTK_VER//./-}.tar.gz" -O tk.tar.gz
    rm -rf "tcl-core-${TCLTK_VER//./-}" "tk-core-${TCLTK_VER//./-}"
    tar xzf tcl.tar.gz
    tar xzf tk.tar.gz

    echo "  Building Tcl $TCLTK_VER..."
    TCL_LOG="$BUILD_DIR/tcl_build.log"
    (
        cd "tcl-core-${TCLTK_VER//./-}/unix"
        ./configure --prefix="$PREFIX" --enable-shared --enable-threads
        make -j"$(nproc)"
        make install
    ) >"$TCL_LOG" 2>&1
    if [ ! -f "$PREFIX/lib/libtcl8.6.so" ]; then
        echo "ERROR: Tcl build failed. Log: $TCL_LOG"
        tail -30 "$TCL_LOG"
        exit 1
    fi

    echo "  Building Tk $TCLTK_VER with Xft (checking it's actually enabled)..."
    TK_LOG="$BUILD_DIR/tk_build.log"
    (
        cd "tk-core-${TCLTK_VER//./-}/unix"
        ./configure --prefix="$PREFIX" --enable-shared --enable-threads --with-tcl="$PREFIX/lib"
        make -j"$(nproc)"
        make install
    ) >"$TK_LOG" 2>&1
    if [ ! -f "$PREFIX/lib/libtk8.6.so" ]; then
        echo "ERROR: Tk build failed. Log: $TK_LOG"
        tail -30 "$TK_LOG"
        exit 1
    fi
    if ! grep -q "checking whether to use xft... yes" "$TK_LOG"; then
        echo "ERROR: Tk's own configure did NOT enable Xft in this container"
        echo "       (libXft-devel/fontconfig-devel/freetype-devel may not have"
        echo "       been detected correctly). Relevant configure output:"
        grep -iE 'xft|checking for X' "$TK_LOG"
        exit 1
    fi
    echo "  Confirmed: Tk configured with Xft support."

    echo "  Fetching CPython $PY_SRC_VERSION source..."
    [ -f "python.tar.gz" ] || wget -q "https://github.com/python/cpython/archive/refs/tags/v${PY_SRC_VERSION}.tar.gz" -O python.tar.gz
    rm -rf "cpython-${PY_SRC_VERSION}"
    tar xzf python.tar.gz

    echo "  Building Python $PY_SRC_VERSION against our custom OpenSSL + Tcl/Tk..."
    PY_LOG="$BUILD_DIR/py_build.log"
    (
        cd "cpython-${PY_SRC_VERSION}"
        TCLTK_CFLAGS="-I$PREFIX/include" TCLTK_LIBS="-L$PREFIX/lib -ltcl8.6 -ltk8.6" \
            ./configure --prefix="$PREFIX/py" --enable-shared --with-ensurepip=install \
            --with-openssl="$PREFIX" --with-openssl-rpath=auto
        make -j"$(nproc)"
        make install
    ) >"$PY_LOG" 2>&1
    if [ ! -x "$CUSTOM_PY" ]; then
        echo "ERROR: Python build failed. Log: $PY_LOG"
        tail -30 "$PY_LOG"
        exit 1
    fi
    if ! LD_LIBRARY_PATH="$PREFIX/lib:$PREFIX/py/lib" "$CUSTOM_PY" -c "import tkinter; tkinter.Tcl()" &>/dev/null; then
        echo "ERROR: Python built, but 'import tkinter; tkinter.Tcl()' fails against it."
        echo "       Check $PY_LOG for the _tkinter build step."
        exit 1
    fi
    if ! LD_LIBRARY_PATH="$PREFIX/lib:$PREFIX/py/lib" "$CUSTOM_PY" -c "
import ssl, subprocess
ssl_so = ssl._ssl.__file__
out = subprocess.run(['ldd', ssl_so], capture_output=True, text=True).stdout
assert '$PREFIX/lib' in out, '_ssl is not linked against our own OpenSSL build: ' + out
" &>/dev/null; then
        echo "ERROR: Python built, but _ssl is not linked against our own OpenSSL build."
        echo "       Check $PY_LOG and confirm --with-openssl was picked up (search for"
        echo "       'openssl' near the top of the configure output in that log)."
        exit 1
    fi
    cd "$SCRIPT_DIR"
    echo "  Build complete: $CUSTOM_PY"
fi

echo "Step 3: Provisioning venv from our custom-built Python (not managed)..."
# LD_LIBRARY_PATH must be exported BEFORE uv venv runs: uv has to execute
# CUSTOM_PY itself to inspect/validate it, and that binary is linked against
# our custom-built libpython3.11.so.1.0 (not a system copy) - without this
# in place first, uv's own invocation fails with "cannot open shared object
# file" before the venv is ever created.
export LD_LIBRARY_PATH="$PREFIX/lib:$PREFIX/py/lib:$LD_LIBRARY_PATH"
export PYINSTALLER_PYTHON_LIBRARY="$(find "$PREFIX/py/lib" -name "libpython3.11.so*" | head -1)"

uv venv "$SCRIPT_DIR/.venv-manylinux" --python "$CUSTOM_PY" --python-preference only-system
source "$SCRIPT_DIR/.venv-manylinux/bin/activate"
echo "  Using: $(python3 --version) at $(command -v python3)"

echo "Step 4: Upgrading toolchain dependencies inside the clean workspace..."
# PyInstaller pin bumped 5.13.2 -> 6.14.2: 5.13.2 has a confirmed,
# won't-fix upstream bug (base_library.zip drags in ipaddress via
# pathlib/urllib ahead of the bootstrap loader existing, on Python builds
# that import ipaddress eagerly) - see the full explanation in
# build-onefile.sh's matching Step 4 comment. PyInstaller 6.0+ fixes this
# at the source by no longer bundling pathlib/urllib into base_library.zip.
uv pip install "setuptools<82.0.0" pyinstaller==6.14.2

# Drag and drop of ISO files on Linux (XDND) comes from the tkdnd Tcl extension,
# which tkinterdnd2 ships prebuilt. Optional: if it can't be installed the app is
# built without it and keeps its Browse buttons (see uui_engine/dragdrop.py).
DND_FLAGS=()
if uv pip install "tkinterdnd2>=0.4,<0.5"; then
    DND_FLAGS=(--collect-all=tkinterdnd2)
    # libtkdnd links against libXcursor, which the image may not have. Installed
    # here, not in Step 2, because Step 2 is skipped on a cache hit and every
    # `docker run --rm` starts from a fresh container. Once it is present,
    # PyInstaller's dependency scan can bundle it; Step 5b verifies that.
    echo "  Installing tkdnd runtime dependencies via yum..."
    yum install -y libXcursor
else
    echo "  WARNING: tkinterdnd2 could not be installed - building without drag and drop."
fi

echo "Step 4b: Confirming Tkinter (with Xft) is actually usable in this interpreter..."
python3 -c "
import tkinter, subprocess
tkinter.Tcl()
so = __import__('_tkinter').__file__
out = subprocess.run(['ldd', so], capture_output=True, text=True).stdout
assert 'libXft.so' in out, 'Xft not linked - something is wrong with the build'
print('  tkinter OK:', tkinter.TkVersion, '- Xft confirmed linked')
"

DATA_FLAGS=("--add-data=distros.json:.")
[ -f "$SCRIPT_DIR/iso_sources.json" ] && DATA_FLAGS+=("--add-data=iso_sources.json:.")
[ -f "$SCRIPT_DIR/UUI-Copying.txt" ]  && DATA_FLAGS+=("--add-data=UUI-Copying.txt:.")
[ -f "$SCRIPT_DIR/images/usb-logo-nsis.png" ] && DATA_FLAGS+=("--add-data=images/usb-logo-nsis.png:images")
[ -f "$SCRIPT_DIR/images/uui.ico" ]           && DATA_FLAGS+=("--add-data=images/uui.ico:images")
# uui.png is what UUIApp._set_window_icon() uses via iconphoto() for the
# Linux dock/taskbar icon (uui.ico/iconbitmap() is Windows-only).
[ -f "$SCRIPT_DIR/images/uui.png" ]           && DATA_FLAGS+=("--add-data=images/uui.png:images")
[ -f "$SCRIPT_DIR/images/uui.png" ] || echo "WARNING: images/uui.png not found - the Linux dock/taskbar icon will be blank."
# PyInstaller's --add-data recursively bundles a whole directory when SRC
# is a directory - this pulls in the unpacked, official UUI4Linux/ventoy-*/
# (Ventoy2Disk.sh + payload, unpacked from Ventoy's own, unmodified
# ventoy-<version>-linux.tar.gz in the staging step below) and
# UUI4Linux/UUIFILES/ (theme + ventoy.json) in one shot.
# UUI4Windows/ is NOT bundled here - it's Windows-only content.
#
# Same arch-filtering + GUI-frontend stripping as build-onefile.sh (ported
# here since this container path was bundling UUI4Linux completely
# unfiltered until now): a onefile binary is architecture-specific, so
# UUI4Linux/ventoy-*/tool/<arch>/ copies for any arch other than the one
# this container targets can never run and are dead weight; the container
# always builds x86_64 output, hence VENTOY_ARCH is fixed rather than
# detected via uname -m (detecting the CONTAINER's arch would be correct by
# coincidence today, but fixing it explicitly documents that this script is
# x86_64-only, matching the manylinux2014_x86_64 image pinned at the top of
# build-manylinux2014.sh).
VENTOY_ARCH="x86_64"
if [ -d "$SCRIPT_DIR/UUI4Linux" ]; then
    # UUIFILES/ is the shared UUI payload (theme, default ventoy.json; the boot stub is downloaded on demand).
    # It is bundled along with the rest of UUI4Linux/ below; these are warnings
    # only, matching the checks in build-onefile.bat / build-standalone.bat.
    [ -f "$SCRIPT_DIR/UUI4Linux/UUIFILES/ventoy/theme/UUI/theme.txt" ] || echo "WARNING: UUI4Linux/UUIFILES/ventoy/theme/UUI/theme.txt not found - Prepare Drive will skip the UUI Ventoy theme."
    [ -f "$SCRIPT_DIR/UUI4Linux/UUIFILES/ventoy/ventoy.json" ] || echo "WARNING: UUI4Linux/UUIFILES/ventoy/ventoy.json not found - Prepare Drive will skip deploying the default ventoy.json."
    # Always build from a staged copy: Ventoy's official, unmodified
    # ventoy-<ver>-linux.tar.gz is kept in UUI4Linux/ exactly as downloaded
    # and unpacked HERE (never bundled itself, never unpacked at runtime in
    # the built app). To update Ventoy: drop the new official tarball into
    # UUI4Linux/ - the newest version is the one that gets bundled.
    STAGED_UUI4LINUX="$SCRIPT_DIR/.build_staging/UUI4Linux"
    rm -rf "$SCRIPT_DIR/.build_staging"
    mkdir -p "$SCRIPT_DIR/.build_staging"
    cp -r "$SCRIPT_DIR/UUI4Linux" "$STAGED_UUI4LINUX"
    for tb in "$STAGED_UUI4LINUX"/ventoy-*-linux.tar.gz; do
        [ -f "$tb" ] || continue
        top=$(tar -tzf "$tb" | sed -e 's#^\./##' -e '/^$/d' | cut -d/ -f1 | sed -n '1p')   # entries are './ventoy-X/...'
        case "$top" in
            ventoy-*) ;;
            *) echo "ERROR: $tb doesn't look like an official Ventoy linux tarball (top folder '$top')"; exit 1 ;;
        esac
        if [ ! -d "$STAGED_UUI4LINUX/$top" ]; then
            echo "  Unpacking $(basename "$tb") ..."
            tar -xzf "$tb" -C "$STAGED_UUI4LINUX"
        fi
        rm -f "$tb"
    done
    # Only the newest Ventoy gets bundled (the app would pick it at runtime
    # anyway) - drop any older extracted ventoy-<ver> folder from the stage.
    NEWEST_VENTOY=""
    for d in "$STAGED_UUI4LINUX"/ventoy-*/; do
        [ -d "$d" ] && echo "$(basename "$d")"
    done | sort -V > "$SCRIPT_DIR/.build_staging/ventoy_dirs.txt" || true
    NEWEST_VENTOY="$(tail -n1 "$SCRIPT_DIR/.build_staging/ventoy_dirs.txt" 2>/dev/null || true)"
    rm -f "$SCRIPT_DIR/.build_staging/ventoy_dirs.txt"
    for d in "$STAGED_UUI4LINUX"/ventoy-*/; do
        [ -d "$d" ] || continue
        if [ "$(basename "$d")" != "$NEWEST_VENTOY" ]; then
            echo "  Dropping older Ventoy folder $(basename "$d") from the bundle"
            rm -rf "$d"
        fi
    done
    if [ -z "$NEWEST_VENTOY" ]; then
        echo "WARNING: no ventoy-<version>-linux.tar.gz (or ventoy-<version>/ folder) in UUI4Linux/ - Prepare/Update Drive will fail at runtime."
    elif [ ! -f "$STAGED_UUI4LINUX/$NEWEST_VENTOY/Ventoy2Disk.sh" ] && [ ! -f "$STAGED_UUI4LINUX/$NEWEST_VENTOY/UUI2Disk.sh" ]; then
        echo "ERROR: $NEWEST_VENTOY has no Ventoy2Disk.sh - is this an official Ventoy Linux release?"
        exit 1
    else
        echo "  Bundling Ventoy: $NEWEST_VENTOY"
    fi
    echo "Step 4c: Staging UUI4Linux with only the '$VENTOY_ARCH' Ventoy tool arch..."
    for arch_dir in "$STAGED_UUI4LINUX"/ventoy-*/tool/*/; do
        [ -d "$arch_dir" ] || continue
        arch_name="$(basename "$arch_dir")"
        if [ "$arch_name" != "$VENTOY_ARCH" ]; then
            rm -rf "$arch_dir"
        fi
    done
    BEFORE_SIZE=$(du -sh "$SCRIPT_DIR/UUI4Linux" 2>/dev/null | cut -f1)
    AFTER_SIZE=$(du -sh "$STAGED_UUI4LINUX" 2>/dev/null | cut -f1)
    echo "  UUI4Linux: $BEFORE_SIZE -> $AFTER_SIZE after unpacking + arch filtering"

    # Ventoy ships three alternate desktop-GUI frontends for Ventoy2Disk
    # (.gtk2/.gtk3/.qt5) alongside the CLI path this app actually drives
    # (Ventoy2Disk.sh, called with explicit flags - confirmed by grep,
    # neither uui_py.py, uui_engine/, nor Ventoy2Disk.sh itself ever
    # reference .gtk2/.gtk3/.qt5 anywhere). PyInstaller's binary/data
    # reclassification step still detects these as real ELF executables
    # (even though they're only present via --add-data) and resolves
    # THEIR dependency chains too - which drags in a full, otherwise-
    # unused GTK3 + Qt5 + ICU desktop stack (~77MB raw: libgtk-3,
    # libQt5Gui/Widgets/Core, libicudata, and everything beneath them)
    # purely because these three files are sitting in the bundled tree,
    # never because anything in this app calls them. Removing them here
    # is what actually keeps the binary's size sane; arch filtering
    # alone only removes a few MB in comparison.
    # Version-agnostic on purpose: the ventoy-<version> folder is
    # Ventoy's own official linux.tar.gz, extracted as-is (whatever
    # version that is) - nothing in it is hand-edited, so nothing here
    # may hardcode a version. Also drops Ventoy's own GUI/web frontends,
    # which the app never runs (it only drives Ventoy2Disk.sh with
    # explicit flags).
    REMOVED_GUI_SIZE=0
    for vdir in "$STAGED_UUI4LINUX"/ventoy-*/; do
        [ -d "$vdir" ] || continue
        for gui_variant in gtk2 gtk3 qt5; do
            f="${vdir}tool/$VENTOY_ARCH/Ventoy2Disk.$gui_variant"
            if [ -f "$f" ]; then
                REMOVED_GUI_SIZE=$((REMOVED_GUI_SIZE + $(stat -c%s "$f")))
                rm -f "$f"
            fi
        done
        for extra in "${vdir}"WebUI "${vdir}"VentoyGUI.* "${vdir}"VentoyWeb.sh "${vdir}"VentoyPlugson.sh "${vdir}"VentoyVlnk.sh; do
            if [ -e "$extra" ]; then
                REMOVED_GUI_SIZE=$((REMOVED_GUI_SIZE + $(du -sb "$extra" | cut -f1)))
                rm -rf "$extra"
            fi
        done
    done
    if [ "$REMOVED_GUI_SIZE" -gt 0 ]; then
        echo "  Removed unused Ventoy2Disk .gtk2/.gtk3/.qt5 GUI frontends"\
             "($((REMOVED_GUI_SIZE / 1024)) KB) - only Ventoy2Disk.sh (CLI) is ever invoked."
    fi

    DATA_FLAGS+=("--add-data=$STAGED_UUI4LINUX:UUI4Linux")
else
    echo "WARNING: UUI4Linux/ not found - Prepare/Update Drive will fail at runtime."
fi

# UPX (optional, on top of --strip above): see build-onefile.sh's matching
# comment for the full rationale - only compresses the smaller ancillary
# .so files (OpenSSL, sqlite3, zlib/bz2/lzma, py7zr's backend libs, etc.),
# deliberately excluded from libpython3.11.so/libtcl8.6.so/libtk8.6.so and
# the onefile bootloader itself to avoid UPX's self-decompression stub
# hitting a W^X/RELRO-hardening failure in the interpreter's own shared
# library. This container is CentOS 7-based (yum, not apt) - upx isn't in
# the base image or the yum installs above, so this only activates if a
# prior script run or custom Dockerfile layer already added it via EPEL
# ('yum install -y epel-release && yum install -y upx').
UPX_BIN="$(command -v upx || true)"
UPX_FLAGS=()
if [ -n "$UPX_BIN" ]; then
    echo "  Found upx ($($UPX_BIN --version 2>&1 | head -n1)) - enabling for ancillary libs only."
    UPX_EXCLUDE_ARGS=(
        "--upx-exclude=libpython3.11.so*"
        "--upx-exclude=libtcl8.6.so*"
        "--upx-exclude=libtk8.6.so*"
        "--upx-exclude=${APP_NAME}"
    )
    UPX_FLAGS=("--upx-dir=$(dirname "$UPX_BIN")" "${UPX_EXCLUDE_ARGS[@]}")
else
    echo "  upx not found in this container - skipping (add 'yum install -y epel-release && yum install -y upx' to enable; --strip above still applies regardless)."
fi

echo "Step 5: Executing PyInstaller standalone packaging pass..."
# NOT using --collect-all=tkinter (removed from the previous version of
# this script): that sweeps the "tkinter" PACKAGE's own site-packages
# directory tree, which is irrelevant now that this build uses a
# custom-prefix Tcl/Tk (TCL_LIBRARY/TK_LIBRARY live under
# $PREFIX/lib/tcl8.6 and tk8.6, entirely separate from site-packages).
# Relying instead on
# PyInstaller's own built-in hook for _tkinter (hooks/hook-_tkinter.py,
# applied automatically), which queries the actual interpreter being
# frozen via tkinter.Tcl().eval('info library') to find the real
# TCL_LIBRARY/TK_LIBRARY paths - correct for any Tcl/Tk layout, standard
# or custom, so nothing else needs to change here for that.
#
# --collect-submodules=uui_engine: uui_py.py imports it as a real package -
# declared explicitly so a future uui_engine submodule added without a
# corresponding top-level import doesn't silently go missing from the
# bundle.
# --exclude-module=pkg_resources: nothing in the app uses it, but when it's
# bundled PyInstaller's startup hook imports it, and setuptools 80+ then prints
# a deprecation warning every time the app starts.
python3 -m PyInstaller \
    --exclude-module=pkg_resources \
    --onefile \
    --strip \
    "${UPX_FLAGS[@]}" \
    --name="${APP_NAME}" \
    --hidden-import=tkinter \
    --hidden-import=tkinter.ttk \
    --hidden-import=tkinter.filedialog \
    --hidden-import=tkinter.messagebox \
    --hidden-import=ipaddress \
    --collect-submodules=uui_engine \
    "${DND_FLAGS[@]}" \
    "${DATA_FLAGS[@]}" \
    --noconfirm \
    --clean \
    uui_py.py

# --strip: see build-onefile.sh's matching comment - runs the system `strip`
# on every packed binary (our custom-built libpython/libtcl/libtk plus every
# .so extension), removing debug symbol tables with no change to runtime
# behavior. Safer than UPX since it's PyInstaller's own supported flag, not
# a third-party packer with a self-decompression stub. Recovers real size
# since Step 2/3's from-source builds carry full debug symbols by default.

echo "Step 5b: Verifying the bundle against PyInstaller's real manifest..."
# This check catches Python's ./configure picking up an ambient OpenSSL
# inside the manylinux2014 image that never got bundled, which produces a
# binary that runs fine inside the container but fails with "ImportError:
# libssl.so.3: cannot open shared object file" the moment it leaves it. It
# also catches ANY OTHER unresolved runtime dependency in the packed
# binaries, including a missing Xft/fontconfig/freetype link, which is
# exactly the class of gap Step 2 above exists to prevent in the first
# place.
TOC_FILE="$SCRIPT_DIR/build/${APP_NAME}/PKG-00.toc"
if [ -f "$TOC_FILE" ]; then
    python3 - "$TOC_FILE" << 'PYEOF'
import ast, os, subprocess, sys

toc_path = sys.argv[1]
with open(toc_path) as f:
    entries = ast.literal_eval(f.read())[2]

packed = {}
for dest_name, src_path, kind in entries:
    if kind in ('BINARY', 'EXTENSION') and src_path:
        packed[os.path.basename(dest_name)] = src_path

# Base glibc/loader libs assumed present everywhere; core-X11-display-
# server libs deliberately left to the target system, same as
# PyInstaller's own default treatment of GLX/Wayland/Nvidia. The Xft/
# fontconfig/freetype font-rendering stack and OpenSSL are NOT in this
# list on purpose - both are built from source and bundled explicitly
# now, so a gap in either should still fail this check.
BASE_SYSTEM_ALLOWLIST_PATTERNS = [
    r'linux-vdso\.so(\..*)?', r'ld-linux(-x86-64)?\.so(\..*)?',
    r'libc\.so(\..*)?', r'libdl\.so(\..*)?', r'libm\.so(\..*)?',
    r'libpthread\.so(\..*)?', r'librt\.so(\..*)?', r'libthread_db\.so(\..*)?',
    r'libBrokenLocale\.so(\..*)?', r'libanl\.so(\..*)?', r'libcidn\.so(\..*)?',
    r'libcrypt\.so(\..*)?', r'libnsl\.so(\..*)?', r'libnss_.*\.so(\..*)?',
    r'libresolv\.so(\..*)?', r'libutil\.so(\..*)?',
    r'libE?(Open)?GLX?(ESv1_CM|ESv2)?(dispatch)?\.so(\..*)?',
    r'libdrm\.so(\..*)?', r'nvidia_drv\.so', r'libglxserver_nvidia\.so(\..*)?',
    r'libnvidia-egl-(gbm|wayland)\.so(\..*)?',
    r'libnvidia-(cfg|compiler|e?glcore|glsi|glvkspirv|rtcore|allocator|tls|ml)\.so(\..*)?',
    r'lib(EGL|GLX)_nvidia\.so(\..*)?', r'libcuda\.so(\..*)?',
    r'libcudadebugger\.so(\..*)?', r'libxcb\.so(\..*)?', r'libxcb-dri.*\.so(\..*)?',
    r'libwayland.*\.so(\..*)?',
    r'libX11\.so(\..*)?', r'libXext\.so(\..*)?', r'libXss\.so(\..*)?',
    r'libXau\.so(\..*)?', r'libXdmcp\.so(\..*)?',
    r'libbsd\.so(\..*)?', r'libmd\.so(\..*)?',
]
import re
def is_allowlisted(libname):
    return any(re.fullmatch(p, libname) for p in BASE_SYSTEM_ALLOWLIST_PATTERNS)

needed_by = {}
for dest_basename, src_path in packed.items():
    try:
        out = subprocess.run(['ldd', src_path], capture_output=True, text=True).stdout
    except FileNotFoundError:
        print("ERROR: 'ldd' not found in this container - cannot verify.")
        sys.exit(1)
    for line in out.splitlines():
        line = line.strip()
        if '=>' in line:
            libname = line.split('=>')[0].strip()
            needed_by.setdefault(libname, set()).add(dest_basename)
        elif line.endswith('not found'):
            libname = line.split()[0].strip()
            needed_by.setdefault(libname, set()).add(dest_basename)

missing = {
    lib: needers for lib, needers in needed_by.items()
    if lib not in packed and not is_allowlisted(lib)
}

print("Step 5b result:")
if missing:
    for lib, needers in sorted(missing.items()):
        print(f"  MISSING: {lib} is needed by {', '.join(sorted(needers))}"
              f" but is NOT among the {len(packed)} files this build packs.")
    print("")
    print("ERROR: the binary was still produced, but it WILL fail on a user's")
    print("machine that doesn't happen to already have the library/libraries")
    print("above installed system-wide (this is exactly the class of bug that")
    print("shipped once already with libssl.so.3).")
    print("Add the missing file(s) via --add-binary and rebuild before shipping.")
    sys.exit(1)
else:
    print(f"  OK: all {len(packed)} packed binaries resolve fully within the bundle"
          f" itself (excluding the base glibc/loader libs every Linux box has).")
PYEOF
    PY_STATUS=$?
    if [ "$PY_STATUS" -ne 0 ]; then
        exit 1
    fi
else
    echo "  WARNING: expected manifest $TOC_FILE not found - skipping verification."
    echo "  (PyInstaller's internal layout may have changed - do not treat this"
    echo "  build as verified until that's investigated.)"
fi

OUTPUT="$SCRIPT_DIR/dist/${APP_NAME}"
if [ -f "$OUTPUT" ]; then
    echo ""
    echo "Binary produced inside container. Max GLIBC symbol required:"
    strings "$OUTPUT" | grep -o 'GLIBC_[0-9.]*' | sort -V | uniq | tail -n1

    # Smoke test (only relevant if UPX was actually enabled above): the
    # CentOS 7 base image is x86_64, same arch as the binary just built, so
    # it CAN execute here in principle - the app has no headless/--version
    # mode, so this needs a virtual display via xvfb-run, which this
    # minimal build container almost certainly does not have installed.
    # This is intentionally best-effort: a missing xvfb-run here is NOT
    # treated as an error, since UPX itself is opt-in and off by default in
    # this container (see the "upx not found" message above). If UPX WAS
    # enabled, verify the binary launches on a real desktop (inside or
    # outside this container) before shipping - this step is a convenience
    # when possible, not a substitute for that.
    if [ -n "$UPX_BIN" ]; then
        if command -v xvfb-run &>/dev/null; then
            echo ""
            echo "Smoke-testing the UPX-compressed binary under Xvfb..."
            if timeout 15 xvfb-run -a "$OUTPUT" &
            then
                SMOKE_PID=$!
                sleep 5
                if kill -0 "$SMOKE_PID" 2>/dev/null; then
                    echo "  OK: binary is still running after 5s (reached the Tk main loop) - killing test instance."
                    kill "$SMOKE_PID" 2>/dev/null || true
                    wait "$SMOKE_PID" 2>/dev/null || true   # it was stopped on purpose: don't let set -e end the build
                else
                    SMOKE_STATUS=0
                    wait "$SMOKE_PID" 2>/dev/null || SMOKE_STATUS=$?
                    echo "  WARNING: binary exited on its own within 5s (status $SMOKE_STATUS)."
                    echo "  Possible UPX/decompression failure - verify on a real desktop before shipping."
                fi
            else
                echo "  WARNING: could not launch binary under xvfb-run for the smoke test."
            fi
        else
            echo ""
            echo "NOTE: upx was enabled but this container has no xvfb-run, so the"
            echo "UPX-compressed binary could not be smoke-tested here. Launch"
            echo "$OUTPUT on a real desktop (or a host with Xvfb) before shipping."
        fi
    fi

    echo "Compressing for sharing (tar.xz - far better ratio on an ELF binary than zip) ..."
    ARCHIVE="$SCRIPT_DIR/dist/${APP_NAME}-linux-x86_64.tar.xz"
    tar -cJf "$ARCHIVE" -C "$SCRIPT_DIR/dist" "${APP_NAME}"
    if [ -f "$ARCHIVE" ]; then
        echo "Done: $ARCHIVE"
    else
        echo "WARNING: tar/xz compression failed - the outer build-manylinux2014.sh will report the uncompressed path instead."
    fi
else
    echo "ERROR: PyInstaller did not produce $OUTPUT"
    exit 1
fi
