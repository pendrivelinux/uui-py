#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# UUI-Python — Linux Universal Standalone Binary Script
# Builds a fully self-contained Python 3.11 + Tcl/Tk 8.6.14, COMPILED FROM
# SOURCE TOGETHER by this script, with Xft/FreeType anti-aliased font support
# enabled in Tk. Neither this host's system Python nor its system Tk are
# used at all - this sidesteps two problems:
#
#   1. Using the HOST'S SYSTEM Python + Tk (for Xft) has a hard runtime
#      dependency on libBLT on at least one build host - the binary worked
#      under sudo but failed for a normal user with "ImportError:
#      libBLT.2.5.so.8.6: cannot open shared object file", and extensive
#      remote debugging never isolated the exact mechanism. The host-Python
#      approach can work around this with --collect-all=tkinter, which is a
#      real fix but pulls in the whole system Tcl/Tk directory tree
#      (including libBLT itself) rather than avoiding the dependency in the
#      first place.
#   2. uv's MANAGED/PORTABLE Python sidesteps libBLT entirely (confirmed
#      working both with and without sudo), but its bundled Tcl/Tk has no
#      Xft support at all - fonts render as jagged old X11 bitmap fonts.
#
# This script builds Tcl/Tk 8.6.14 from source with Xft enabled, THEN
# compiles Python 3.11.9 from source directly against that specific build,
# so there's no ABI guessing between a separately-built Tk and whatever
# Tcl/Tk version a managed Python happens to bundle - we control the whole
# chain and it's verified to match exactly (confirmed: configure detects
# _tkinter, builds cleanly, `import tkinter` + `tkinter.Tcl()` work end to
# end against libtk8.6.so linked with -DHAVE_XFT=1). Because this Tk build
# has no dependency on the system's libBLT-linked Tk at all, --collect-all
# =tkinter is dropped below in favor of PyInstaller's own built-in
# hook-_tkinter.py (see the comment above the PyInstaller invocation).
#
# Runtime dependency chain (verified via ldd on the built _tkinter.so):
# libtcl8.6.so, libtk8.6.so (ours, bundled explicitly) -> libXft,
# libfontconfig, libfreetype, libXrender, libexpat, libpng16, libbz2,
# libbrotlidec/libbrotlicommon (font-rendering stack - bundled explicitly,
# since these vary enough across distros that depending on the target
# machine's own copies isn't safe) -> libX11, libXext, libxcb, libXau,
# libXdmcp, libXss (core X11 display-server libs - deliberately LEFT to the
# system, same as PyInstaller's own default treatment of GLX/Wayland/Nvidia
# libs: virtually guaranteed present on any machine that can run an X11 GUI
# app at all, and a bundled copy mismatched with the target's own X server
# can break worse than relying on the system's).
#
# PyInstaller stays pinned to 6.14.2 here (not 5.13.2): 5.13.2 has a
# confirmed, won't-fix upstream bug on newer Python 3.10.x/3.11.x patch
# releases where pathlib/urllib (and therefore ipaddress) get baked into
# base_library.zip, which the bootstrap loader reads before --hidden-import
# has anywhere to take effect -
# https://github.com/pyinstaller/pyinstaller/issues/8912. 6.14.2 fixes this
# by moving those modules into the PYZ archive instead.
#
# COST: this compiles Python AND Tcl/Tk from source, which takes several
# minutes the first time. Results are cached in .pybuild/ across runs -
# delete that directory to force a clean rebuild (e.g. after bumping the
# pinned versions below).
#
# TRADE-OFF: this drops the "runs on glibc 2.17 (RHEL7-era, 2014)"
# portability claim (that's what build-manylinux2014.sh
# is for, if you need it) - the resulting binary needs a glibc roughly as
# new as this build host's.
#
# Requirements: build-essential and X11/Xft/fontconfig/freetype dev headers
# (the script will apt-install what's missing — needs sudo the first time).
# Usage: bash build-onefile.sh
# ─────────────────────────────────────────────────────────────────────────────
set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE}")" && pwd)"

if [ ! -f "$SCRIPT_DIR/uui_py.py" ]; then
    echo "ERROR: uui_py.py not found in $SCRIPT_DIR"
    exit 1
fi

if [ ! -d "$SCRIPT_DIR/uui_engine" ]; then
    echo "ERROR: uui_engine/ package not found in $SCRIPT_DIR"
    exit 1
fi

if [ ! -f "$SCRIPT_DIR/distros.json" ]; then
    echo "ERROR: distros.json not found - the app has no distro catalog without it."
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
OUTPUT="$SCRIPT_DIR/dist/uui_py-${APP_VER}"

# Ventoy's official, unmodified release is used as-is (no forked UUI2Disk.sh):
# UUI4Linux/ventoy-<version>-linux.tar.gz (or an already-extracted
# ventoy-<version>/ folder). The staging step below unpacks and slims it.
# Download the latest official Ventoy tarball into UUI4Linux/ (older ones are removed).
# Offline it keeps what is already there; UUI_SKIP_VENTOY_FETCH=1 skips it.
if [ -f "$SCRIPT_DIR/fetch_ventoy.py" ] && command -v python3 >/dev/null 2>&1; then
    echo "Checking for the latest Ventoy..."
    python3 "$SCRIPT_DIR/fetch_ventoy.py" --linux || true
fi
VENTOY_LINUX_FOUND=""
for f in "$SCRIPT_DIR"/UUI4Linux/ventoy-*-linux.tar.gz "$SCRIPT_DIR"/UUI4Linux/ventoy-*/Ventoy2Disk.sh "$SCRIPT_DIR"/UUI4Linux/ventoy-*/UUI2Disk.sh; do
    [ -f "$f" ] && VENTOY_LINUX_FOUND="$f" && break
done
if [ -z "$VENTOY_LINUX_FOUND" ]; then
    echo "WARNING: No UUI4Linux/ventoy-<version>-linux.tar.gz found - Prepare/Update Drive will fail at runtime."
    echo "         Drop Ventoy's official ventoy-<version>-linux.tar.gz into UUI4Linux/ - Install/Remove/Wipe still work without it."
fi

# Clean up any old broken virtual environments or temporary staging structures.
# .pybuild/ is intentionally NOT wiped here - it holds the cached custom
# Python+Tcl/Tk build (see Step 2's cache-hit check below), which is the
# whole point of this script; delete it manually to force a clean rebuild.
# build/ and dist/ keep anything from build-manylinux2014.sh (the *-legacy files):
# only this script's own uui_py-<version> output is cleared.
rm -rf "$SCRIPT_DIR/.venv" "$SCRIPT_DIR/.build_staging"
for _d in "$SCRIPT_DIR/build" "$SCRIPT_DIR/dist"; do
    [ -d "$_d" ] && find "$_d" -maxdepth 1 -name 'uui_py-*' ! -name '*-legacy*' -exec rm -rf {} + 2>/dev/null
done
rm -f "$SCRIPT_DIR"/uui_py-*[0-9].spec

echo "Step 1: Instantly fetching official 'uv' binary using host tools..."
if ! command -v uv &>/dev/null; then
    echo "  Installing uv via host Python pip subsystem..."
    python3 -m pip install --quiet --user uv || sudo apt install -y uv || snap install uv --classic
fi

export PATH="$HOME/.local/bin:$PATH"
echo "  uv version: $(uv --version)"

echo "Step 2: Building Tcl/Tk 8.6.14 with Xft, then Python 3.11.9 against it..."
TCLTK_VER="8.6.14"
PY_SRC_VERSION="3.11.9"
BUILD_DIR="$SCRIPT_DIR/.pybuild"
PREFIX="$BUILD_DIR/opt"
CUSTOM_PY="$PREFIX/py/bin/python3.11"

# Cache hit: skip the whole source-build if a previous run already produced
# a working interpreter with Xft-enabled Tk. Delete .pybuild/ to force a
# clean rebuild (e.g. after bumping TCLTK_VER/PY_SRC_VERSION above).
NEED_BUILD=1
if [ -x "$CUSTOM_PY" ]; then
    if LD_LIBRARY_PATH="$PREFIX/lib:$PREFIX/py/lib:$LD_LIBRARY_PATH" "$CUSTOM_PY" -c "
import tkinter, subprocess
tkinter.Tcl()
so = __import__('_tkinter').__file__
out = subprocess.run(['ldd', so], capture_output=True, text=True).stdout
assert 'libXft.so' in out, 'cached build has no Xft linkage'
# Tcl bakes the directory it was configured with into libtcl. A toolchain built
# somewhere else (e.g. inside the manylinux container, where this folder is /io)
# still passes tkinter.Tcl() from the build tree - Tcl finds its library relative
# to the executable - but fails as soon as it runs from the venv (Step 3b).
baked = tkinter.Tcl().eval('::tcl::pkgconfig get libdir,runtime')
assert baked == '$PREFIX/lib', 'cached Tcl was configured for ' + baked
" &>/dev/null; then
        echo "  Cache hit: $CUSTOM_PY already built with a working Xft-enabled Tk - skipping rebuild."
        NEED_BUILD=0
    else
        echo "  Cached build in .pybuild/ exists but failed verification (broken, or built for a"
        echo "  different path, e.g. by an older build-manylinux2014.sh) - rebuilding from scratch."
        # Start clean: the Tcl/Tk steps below only check that the .so files exist, so
        # leftovers from the bad build would otherwise be kept and reused.
        rm -rf "$PREFIX" "$SCRIPT_DIR/.venv"
    fi
fi

if [ "$NEED_BUILD" -eq 1 ]; then
    echo "  Installing build dependencies (needs sudo)..."
    sudo apt update -qq
    sudo apt install -y build-essential wget \
        libssl-dev zlib1g-dev libbz2-dev libreadline-dev libsqlite3-dev \
        libffi-dev liblzma-dev libncurses5-dev libgdbm-dev uuid-dev \
        libx11-dev libxext-dev libxss-dev libxft-dev libfontconfig1-dev libfreetype6-dev

    mkdir -p "$BUILD_DIR" "$PREFIX"
    cd "$BUILD_DIR"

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
        echo "ERROR: Tk's own configure did NOT enable Xft on this build host"
        echo "       (libxft-dev/libfontconfig1-dev/libfreetype6-dev may not have"
        echo "       been detected correctly). Relevant configure output:"
        grep -iE 'xft|checking for X' "$TK_LOG"
        exit 1
    fi
    echo "  Confirmed: Tk configured with Xft support."

    echo "  Fetching CPython $PY_SRC_VERSION source..."
    [ -f "python.tar.gz" ] || wget -q "https://github.com/python/cpython/archive/refs/tags/v${PY_SRC_VERSION}.tar.gz" -O python.tar.gz
    rm -rf "cpython-${PY_SRC_VERSION}"
    tar xzf python.tar.gz

    echo "  Building Python $PY_SRC_VERSION against our custom Tcl/Tk..."
    PY_LOG="$BUILD_DIR/py_build.log"
    (
        cd "cpython-${PY_SRC_VERSION}"
        TCLTK_CFLAGS="-I$PREFIX/include" TCLTK_LIBS="-L$PREFIX/lib -ltcl8.6 -ltk8.6" \
            ./configure --prefix="$PREFIX/py" --enable-shared --with-ensurepip=install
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
    cd "$SCRIPT_DIR"
    echo "  Build complete: $CUSTOM_PY"
fi

echo "Step 3: Provisioning venv from our custom-built Python (not system, not managed)..."
# LD_LIBRARY_PATH must be exported BEFORE uv venv runs: uv has to execute
# CUSTOM_PY itself to inspect/validate it, and that binary is linked against
# our custom-built libpython3.11.so.1.0 (not a system copy), so without this
# in place first uv's own invocation fails with "cannot open shared object
# file" before the venv is ever created.
export LD_LIBRARY_PATH="$PREFIX/lib:$PREFIX/py/lib:$LD_LIBRARY_PATH"
# Inside the venv the interpreter is .venv/bin/python3, so Tcl/Tk can no longer find
# their script libraries relative to the executable ("Can't find a usable init.tcl").
# Point them at the real ones explicitly.
export TCL_LIBRARY="$PREFIX/lib/tcl8.6"
export TK_LIBRARY="$PREFIX/lib/tk8.6"
export PYINSTALLER_PYTHON_LIBRARY="$(find "$PREFIX/py/lib" -name "libpython3.11.so*" | head -1)"

uv venv "$SCRIPT_DIR/.venv" --python "$CUSTOM_PY" --python-preference only-system
source "$SCRIPT_DIR/.venv/bin/activate"
echo "  Using: $(python3 --version) at $(command -v python3)"

echo "Step 3b: Confirming Tkinter (with Xft) is actually usable in this interpreter..."
python3 -c "
import tkinter, subprocess
tkinter.Tcl()
so = __import__('_tkinter').__file__
out = subprocess.run(['ldd', so], capture_output=True, text=True).stdout
assert 'libXft.so' in out, 'Xft not linked - something is wrong with the build'
print('  tkinter OK:', tkinter.TkVersion, '- Xft confirmed linked')
"

echo "Step 4: Upgrading toolchain dependencies inside the clean workspace..."
# Pinned to 6.14.2 for the same reason - see the header comment above for
# the ipaddress/base_library.zip bug in 5.13.2.
#
uv pip install "setuptools<82.0.0" pyinstaller==6.14.2

# Drag and drop of ISO files on Linux (XDND) comes from the tkdnd Tcl extension,
# which tkinterdnd2 ships prebuilt. Optional: if it can't be installed the app is
# built without it and keeps its Browse buttons (see uui_engine/dragdrop.py).
DND_FLAGS=()
if uv pip install "tkinterdnd2>=0.4,<0.5"; then
    DND_FLAGS=(--collect-all=tkinterdnd2)
else
    echo "  WARNING: tkinterdnd2 could not be installed - building without drag and drop."
fi

DATA_FLAGS=("--add-data=distros.json:.")
[ -f "$SCRIPT_DIR/iso_sources.json" ] && DATA_FLAGS+=("--add-data=iso_sources.json:.")
[ -f "$SCRIPT_DIR/UUI-Copying.txt" ]  && DATA_FLAGS+=("--add-data=UUI-Copying.txt:.")
[ -f "$SCRIPT_DIR/images/usb-logo-nsis.png" ] && DATA_FLAGS+=("--add-data=images/usb-logo-nsis.png:images")
[ -f "$SCRIPT_DIR/images/uui.ico" ]           && DATA_FLAGS+=("--add-data=images/uui.ico:images")
# uui.png is a plain square PNG (NOT usb-logo-nsis.png, which is a wide
# header banner) - UUIApp._set_window_icon() uses it via iconphoto() on
# Linux, since iconbitmap()+.ico is Windows-only. Without this the app
# shows up in GNOME/KDE docks with no icon at all - see that method's
# docstring in uui_py.py for the full explanation.
[ -f "$SCRIPT_DIR/images/uui.png" ]           && DATA_FLAGS+=("--add-data=images/uui.png:images")
[ -f "$SCRIPT_DIR/images/uui.png" ] || echo "WARNING: images/uui.png not found - the Linux dock/taskbar icon will be blank (Windows is unaffected, it uses uui.ico)."
[ -f "$SCRIPT_DIR/iso_sources.json" ] || echo "WARNING: iso_sources.json not found - the Download ISO button will never appear for any distro."
[ -f "$SCRIPT_DIR/images/usb-logo-nsis.png" ] || echo "WARNING: images/usb-logo-nsis.png not found - the header logo will fall back to text."

# UUI4Linux/ventoy-*/tool/ (from Ventoy's official tarball) ships Ventoy2Disk's
# helper binaries built for each arch separately (x86_64, aarch64, i386 and
# mips64el at last check). A PyInstaller
# onefile binary is itself architecture-specific - the frozen Python
# interpreter, Tcl/Tk, and bootloader only run on the arch they were built
# on - so an x86_64 build can never execute the aarch64 copy anyway.
# Bundling both was pure dead weight. Staging a filtered copy that keeps
# only the host's own arch means this same script stays correct if it's
# ever run on an actual aarch64 build host later, rather than needing
# separate hardcoded logic per target.
HOST_ARCH="$(uname -m)"
case "$HOST_ARCH" in
    x86_64)               VENTOY_ARCH="x86_64" ;;
    aarch64|arm64)        VENTOY_ARCH="aarch64" ;;
    i386|i486|i586|i686)  VENTOY_ARCH="i386" ;;
    mips64el)              VENTOY_ARCH="mips64el" ;;
    *) echo "  WARNING: unrecognized host arch '$HOST_ARCH' - keeping all Ventoy tool arches bundled."
       VENTOY_ARCH="" ;;
esac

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
    if [ -n "$VENTOY_ARCH" ]; then
        echo "Step 4b: Staging UUI4Linux with only the '$VENTOY_ARCH' Ventoy tool arch (host: $HOST_ARCH)..."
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
        DATA_FLAGS+=("--add-data=$STAGED_UUI4LINUX:UUI4Linux")
    fi
else
    echo "WARNING: UUI4Linux/ not found - Prepare/Update Drive will fail at runtime."
fi

# UPX (optional, on top of --strip above): only compresses the SMALLER
# ancillary .so files PyInstaller packs (OpenSSL, sqlite3, zlib/bz2/lzma,
# the py7zr backend libs, etc.) via --upx-exclude on everything else.
# Deliberately NOT applied to libpython3.11.so, libtcl8.6.so, or
# libtk8.6.so: UPX wraps a binary in a self-decompressing stub that has to
# unpack itself into memory before anything can run against it, and
# there's a known failure class where that trips W^X / RELRO-hardening on
# some kernels specifically for the interpreter's own shared library and
# for libs loaded very early via dlopen - a segfault there means the app
# never starts at all on that one user's machine, which is a far worse
# outcome than shipping a few extra MB. The ancillary libs excluded from
# that risk are dlopen'd later, after the interpreter is already up, so
# the failure mode doesn't apply to them the same way.
# UPX_EXCLUDE_ARGS is deliberately a real bash array (not a string) so
# each --upx-exclude=<pattern> stays a single argv entry - a string here
# would need manual word-splitting and silently break on any future
# pattern containing a space.
UPX_BIN="$(command -v upx || true)"
UPX_FLAGS=()
if [ -n "$UPX_BIN" ]; then
    echo "  Found upx ($($UPX_BIN --version 2>&1 | head -n1)) - enabling for ancillary libs only."
    UPX_EXCLUDE_ARGS=(
        "--upx-exclude=libpython3.11.so*"
        "--upx-exclude=libtcl8.6.so*"
        "--upx-exclude=libtk8.6.so*"
        "--upx-exclude=uui_py-${APP_VER}"
    )
    UPX_FLAGS=("--upx-dir=$(dirname "$UPX_BIN")" "${UPX_EXCLUDE_ARGS[@]}")
else
    echo "  upx not found - skipping (install via 'sudo apt install upx-ucl' for smaller ancillary-lib size; --strip above still applies regardless)."
fi

echo "Step 5: Building via PyInstaller..."
# NOT using --collect-all=tkinter here: that flag is what a host-system-
# Python build needs to work around the system Tk's libBLT dependency on
# some hosts - it sweeps the whole system Tcl/Tk directory tree, BLT
# included, as a blunt fix. Our custom Tk was built from source without any
# BLT linkage at all, so that whole failure mode doesn't apply here, and
# --collect-all=tkinter would also be pulling from the wrong tree anyway
# (this custom-prefix Tcl/Tk lives under $PREFIX/lib/tcl8.6 and tk8.6, not
# inside tkinter's own site-packages directory). Instead we rely on
# PyInstaller's own built-in hook for _tkinter (hooks/hook-_tkinter.py,
# applied automatically, no flag needed), which queries the ACTUAL
# interpreter being frozen via tkinter.Tcl().eval('info library') to find
# the real TCL_LIBRARY/TK_LIBRARY paths and bundles those directories -
# correct for any Tcl/Tk layout, standard or custom.
#
# --collect-submodules=uui_engine: uui_py.py imports it as a real package
# (`from uui_engine import drives, distros, install, prepare, wipe,
# wintogo, testboot`) - declared explicitly so a future uui_engine
# submodule added without a corresponding top-level import doesn't silently
# go missing from the bundle.
#
# PortableEMU (a bundled portable QEMU) is deliberately NOT bundled here -
# see uui_engine/testboot.py's find_qemu_binary()/_qemu_install_hint(): on
# Linux this looks for a system-installed qemu-system-x86_64 on PATH first,
# and shows a distro-aware install command if it's missing, rather than
# trying to redistribute a portable Linux QEMU build.
# --hidden-import=ipaddress: NOT an app dependency - it's PyInstaller's OWN
# bootstrap loader's dependency (pyimod02_importers.py -> pathlib ->
# urllib.parse -> ipaddress). Left in as a harmless no-op safety net - the
# real fix for the crash this used to cause is the PyInstaller 6.14.2 pin
# in Step 4 above.
# --exclude-module=pkg_resources: nothing in the app uses it, but when it's
# bundled PyInstaller's startup hook imports it, and setuptools 80+ then prints
# a deprecation warning every time the app starts.
python3 -m PyInstaller \
    --exclude-module=pkg_resources \
    --onefile \
    --strip \
    "${UPX_FLAGS[@]}" \
    --name="uui_py-${APP_VER}" \
    --hidden-import=tkinter \
    --hidden-import=tkinter.ttk \
    --hidden-import=tkinter.filedialog \
    --hidden-import=tkinter.messagebox \
    --hidden-import=ipaddress \
    --collect-submodules=uui_engine \
    "${DND_FLAGS[@]}" \
    "${DATA_FLAGS[@]}" \
    --specpath "$SCRIPT_DIR" \
    --noconfirm \
    --clean \
    uui_py.py

# --strip above runs the system `strip` on every binary/extension PyInstaller
# packs (our custom-built libpython3.11.so, libtcl8.6.so, libtk8.6.so, and
# every .so extension module), deleting debug symbol tables the running app
# never reads. Unlike UPX this changes nothing about how the binaries
# execute - it's PyInstaller's own supported flag, not a third-party packer -
# so there's no self-decompression stub for hardened kernels or AV
# heuristics to trip on. Since our Tcl/Tk/Python are compiled from source
# with no strip step in Step 2 above, they almost certainly still carry full
# debug symbols going into this stage, so this should recover real size with
# zero behavior risk. Verify Step 5b/5c below still passes after enabling
# this - stripping is not expected to change any binary's dependency list.

echo "Step 5b/5c: Verifying the bundle against PyInstaller's real manifest..."
# A thorough dependency-resolution check - still worth keeping even
# though the managed-Python path isn't expected to hit the libBLT class
# of bug, since it catches ANY unresolved runtime dependency, not just
# BLT specifically. A simpler ldd-over-staging-dir check would only catch
# problems in files actually present in the staging dir; this PKG-00.toc-
# driven pass is more thorough.
TOC_FILE="$SCRIPT_DIR/build/uui_py-${APP_VER}/PKG-00.toc"
if [ -f "$TOC_FILE" ]; then
    python3 - "$TOC_FILE" << 'PYEOF'
import ast, os, subprocess, sys

toc_path = sys.argv[1]
with open(toc_path) as f:
    entries = ast.literal_eval(f.read())[2]

# Every BINARY/EXTENSION PyInstaller decided to pack: dest basename -> real
# source path (source path still exists on this build host right now).
packed = {}
for dest_name, src_path, kind in entries:
    if kind in ('BINARY', 'EXTENSION') and src_path:
        packed[os.path.basename(dest_name)] = src_path

# Libraries PyInstaller deliberately never bundles on Linux, by its own
# documented design (see PyInstaller/depend/dylib.py _unix_excludes) - not
# an oversight, an intentional choice: base glibc/loader libs are assumed
# present on every Linux box, and libxcb/GLX/EGL/Wayland/NVIDIA-driver libs
# are tied tightly enough to the target machine's own display server and
# GPU driver that bundling a mismatched copy can break things worse than
# relying on the system's own copy. Anything in this set is expected to
# show up as "unresolved" and is not a real gap.
#
# The core-X11-display-server group below (libX11/libXext/libXss/libxcb/
# libXau/libXdmcp/libbsd/libmd) is added here for the same reason, specific
# to this Xft-enabled Tk build: these are what libtk8.6.so itself links
# against for actually talking to the X server. They're deliberately NOT
# bundled and NOT flagged as missing - virtually guaranteed present on any
# machine that can run an X11 GUI app at all, and a bundled copy mismatched
# with the target's own X server is exactly the kind of thing that breaks
# worse than relying on the system's. The Xft/fontconfig/freetype
# font-rendering stack is NOT in this list on purpose - those DO get
# bundled explicitly (varies enough across distros that depending on the
# target's own copies isn't safe), so a gap there should still fail this
# check.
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

needed_by = {}   # basename -> set of packed files that need it
for dest_basename, src_path in packed.items():
    try:
        out = subprocess.run(['ldd', src_path], capture_output=True, text=True).stdout
    except FileNotFoundError:
        print("ERROR: 'ldd' not found on this build host - cannot verify.")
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
    print("above installed system-wide.")
    print("Add the missing file(s) via --add-binary and rebuild before shipping.")
    sys.exit(1)
else:
    print(f"  OK: all {len(packed)} packed binaries resolve fully within the bundle"
          f" itself (excluding the base glibc/loader libs every Linux box has).")

def is_entry_point(name):
    return '.cpython-' in name or name.startswith('libpython3.')

print("Step 5c result:")
suspect = []
for dest_basename, src_path in packed.items():
    if dest_basename in needed_by and any(
        n != dest_basename for n in needed_by[dest_basename]
    ):
        continue  # something else genuinely needs this one
    if is_entry_point(dest_basename):
        continue  # entry point, not expected to be NEEDED by anything else
    try:
        size = os.path.getsize(src_path)
    except OSError:
        size = 0
    suspect.append((size, dest_basename))

suspect.sort(reverse=True)
if suspect:
    total = sum(s for s, _ in suspect)
    print(f"  {len(suspect)} packed file(s) nothing in the bundle references"
          f" ({total/1024/1024:.1f} MB total). Some may be dlopen'd by name"
          f" (e.g. optional Tcl packages, py7zr's alternate compression"
          f" backends) rather than linked - verify against the actual"
          f" feature before removing, don't assume:")
    for size, name in suspect[:25]:
        print(f"    {size/1024:8.1f} KB  {name}")
    if len(suspect) > 25:
        print(f"    ... and {len(suspect) - 25} more")
else:
    print("  Clean: every packed .so is either an entry point or a real dependency of one.")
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

if [ -f "$OUTPUT" ]; then
    SIZE=$(du -h "$OUTPUT" | cut -f1)
    echo ""
    echo "Built: $OUTPUT ($SIZE)"

    # Smoke test: --strip is very low-risk, but UPX wraps the packed
    # binaries in a self-decompressing stub, and that class of failure
    # (segfault on first launch on some kernel/hardening combos) wouldn't
    # show up anywhere above - PyInstaller reports success even if the
    # result can't actually start. The app has no headless/--version mode
    # (uui_py.py is GUI-only), so this launches the real onefile binary
    # under a virtual display, gives it a few seconds to get through
    # Python/Tcl/Tk startup and reach its main loop, then kills it - a
    # clean SIGTERM/no-crash within that window is enough to prove the
    # UPX-compressed libs decompressed and initialized correctly. This is
    # NOT a full functional test (no drive/root-only paths are exercised).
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
                    echo "  This may be a genuine UPX/decompression failure, OR an unrelated"
                    echo "  early exit (e.g. a startup dialog needing real interaction)."
                    echo "  Re-run with UPX disabled (uninstall/rename upx) and compare before shipping."
                fi
            else
                echo "  WARNING: could not launch binary under xvfb-run for the smoke test."
            fi
        else
            echo ""
            echo "WARNING: upx was used but 'xvfb-run' is not installed, so the UPX-compressed"
            echo "binary could NOT be smoke-tested here (no headless display available)."
            echo "Install it ('sudo apt install xvfb') or manually launch $OUTPUT on a real"
            echo "desktop session before shipping - UPX corruption would show up as an"
            echo "immediate crash or silent exit on first launch."
        fi
    fi

    echo "Compressing for sharing (tar.xz - far better ratio on an ELF binary than zip) ..."
    ARCHIVE="$SCRIPT_DIR/dist/uui_py-${APP_VER}-linux-x86_64.tar.xz"
    tar -cJf "$ARCHIVE" -C "$SCRIPT_DIR/dist" "uui_py-${APP_VER}"
    if [ -f "$ARCHIVE" ]; then
        ARCHIVE_SIZE=$(du -h "$ARCHIVE" | cut -f1)
        echo "Done: $ARCHIVE ($ARCHIVE_SIZE, was $SIZE uncompressed)"
    else
        echo "WARNING: tar/xz compression failed - share $OUTPUT directly instead."
    fi

    echo ""
    echo "Run: sudo ./dist/uui_py-${APP_VER}"
    echo "(root/sudo is needed for mounting drives, formatting, writing"
    echo " persistence files, and Prepare/Update Drive - see uui_py.py's"
    echo " About tab for specifics.)"
    echo ""
    echo "Note: this binary is built against a Python + Tcl/Tk compiled from"
    echo "source together by this script (not this host's system Tk, not a"
    echo "managed/portable Python's non-Xft Tk) - it has no dependency on"
    echo "system-installed Tk/BLT at all, and Tk was built with Xft enabled"
    echo "for anti-aliased fonts. Test both with and without sudo before"
    echo "shipping - the font-rendering libs (Xft/fontconfig/freetype/etc)"
    echo "are bundled explicitly; core X11 display libs (libX11 and similar)"
    echo "are deliberately left to the target system, same as PyInstaller's"
    echo "own default treatment of GLX/Wayland/Nvidia libs. Needs a glibc"
    echo "roughly as new as this build host's - use build-manylinux2014.sh"
    echo "instead if you need glibc 2.17 portability."
else
    echo ""
    echo "ERROR: Build failed — standalone binary was not created."
    exit 1
fi
