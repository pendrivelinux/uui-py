"""
uui_engine/drives.py — cross-platform drive detection for UUI-Python.

Naming: has_uui_folder() checks drive/"UUI" (matching UUI.nsi's own
${FileExists} "$BootDir\\UUI\\*.*" check); has_ventoy_bootloader() checks
for Ventoy's own "ventoy" folder marker, unrelated to branding.

Windows/Linux payload folders: tools\\ lives under UUI4Windows\\tools\\,
alongside UUI4Windows\\AutoUnattend.xml. The theme and ventoy.json are shared
with Linux, in UUI4Linux\\UUIFILES\\. Ventoy itself is used completely stock: the
Windows payload is Ventoy's own ventoy-<version>-windows.zip in
UUI4Windows\\tools\\, and the Linux payload is Ventoy's own
ventoy-<version>-linux.tar.gz in UUI4Linux\\ (or its extracted
ventoy-<version> folder). The newest version of each is picked
automatically - see _find_windows_ventoy_zip() / _find_linux_ventoy_dir()
below and uui_engine/prepare.py's module docstring for the full install
pipeline.

Compiled-Linux-binary LD_LIBRARY_PATH: _clean_subprocess_env() below
detects both PyInstaller (sys.frozen + sys._MEIPASS) and Nuitka
(sys.__compiled__), since PyInstaller's own LD_LIBRARY_PATH override
(pointed at the onefile bundle's temp extraction dir) otherwise leaks
into every subprocess this module makes - lsblk, udisksctl, parted,
wipefs, Ventoy2Disk.sh - causing list_drives() to come back empty on a
compiled Linux binary specifically. testboot.py routes through these
same helpers rather than duplicating them, for the same reason.
"""

from __future__ import annotations
from .errlog import ignored
from .errlog import set_log_file as _errlog_set_file

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import protect

IS_WINDOWS = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"

# Locates bundled read-only assets (distros.json, UUI4Windows/,
# UUI4Linux/, images/), covering both freezer conventions this project
# uses: Nuitka --onefile (Windows builds, build-onefile.bat/
# build-standalone.bat) and PyInstaller --onefile (Linux builds,
# build-onefile.sh/build-manylinux2014*.sh).
#
# PyInstaller extracts --add-data files to a fresh temp directory at
# every launch (sys._MEIPASS), not next to the exe the way Nuitka's
# onefile does - so that branch is checked first and returns directly.
#
# For Nuitka, sys.argv[0] and __compiled__.containing_dir both resolve
# to the exe's own on-disk location, not the temp dir --include-data-
# files extracts into; going through sys.modules["__main__"].__file__
# instead lands inside the actual bootstrap extraction dir. That has to
# be the entry script's __file__ (uui_py.py, at the extraction root),
# not this module's own - drives.py lives at uui_engine/drives.py, and
# Nuitka's onefile extraction preserves that package structure, so this
# module's own __file__ would resolve one directory too deep.
def _get_base_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if main_file:
        return Path(main_file).resolve().parent
    return Path(sys.argv[0]).resolve().parent


# Persistent dir - deliberately NOT the same as BASE_DIR. BASE_DIR is
# correct for bundled read-only assets, but under Nuitka/PyInstaller
# --onefile it's a temp dir recreated fresh every launch, not safe for
# anything that needs to survive to the next run (see build-onefile.bat's
# own comment on why --onefile-tempdir-spec is intentionally skipped).
#
# Two modes (same scheme as YUMI Py):
#   - Normal (default): the per-user app-data folder -
#     %LOCALAPPDATA%\UUI-Python on Windows (Local, not Roaming: this is
#     machine-specific state that should never sync with a roaming
#     profile), ~/.config/uui-python on Linux (respecting $XDG_CONFIG_HOME).
#     Scratch space stays in the OS temp directory.
#   - Portable: if a folder named "uui_py_data" (or a file named
#     "portable.txt") sits next to the running executable, everything -
#     settings AND scratch space - lives in <exe folder>/uui_py_data
#     instead, so the app can run from a USB drive without leaving
#     anything in the host's user profile. The folder is never created
#     automatically: to go portable, create it; delete it to go back.
#     If it isn't writable (Program Files without admin, a read-only
#     medium) the per-user folder is used instead.

PORTABLE_DATA_DIR_NAME = "uui_py_data"
PORTABLE_MODE = False   # True when PERSISTENT_DIR resolved to the portable folder


def _original_uid_gid() -> Optional[Tuple[int, int]]:
    """If running as root on Linux because a normal user's session
    launched us through sudo/pkexec, return that user's (uid, gid) so
    files created while elevated can be handed back instead of staying
    root-owned (which would silently break settings persistence on the
    next unprivileged run). None if not elevated, including a genuine
    root login with no "original user"."""
    if IS_WINDOWS or os.geteuid() != 0:
        return None
    uid_s = os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID")
    if not uid_s:
        return None
    try:
        uid = int(uid_s)
        gid_s = os.environ.get("SUDO_GID")
        if gid_s:
            gid = int(gid_s)
        else:
            import pwd
            gid = pwd.getpwuid(uid).pw_gid
        return uid, gid
    except Exception:
        return None


def reclaim_ownership(path: Path) -> None:
    """Best-effort chown of path back to the pre-elevation user - see
    _original_uid_gid(). No-op (not an error) if not elevated or if the
    chown itself fails."""
    owner = _original_uid_gid()
    if owner:
        try:
            os.chown(path, *owner)
        except Exception:
            ignored()


def _real_user_home() -> Path:
    """Home folder of the person actually using the app. When elevated
    via sudo/pkexec, HOME / XDG_CONFIG_HOME often point at /root, so look
    the original user up by uid instead."""
    owner = _original_uid_gid()
    if owner:
        try:
            import pwd
            return Path(pwd.getpwuid(owner[0]).pw_dir)
        except Exception:
            ignored()
    return Path.home()


def _user_data_dir() -> Optional[Path]:
    """The per-user app-data folder, created if needed. None if it
    can't be created (caller falls back to the exe folder)."""
    if IS_WINDOWS:
        root = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        d = Path(root) / "UUI-Python"
    else:
        if _original_uid_gid():
            root = str(_real_user_home() / ".config")   # ignore root's XDG_CONFIG_HOME
        else:
            root = os.environ.get("XDG_CONFIG_HOME") or str(_real_user_home() / ".config")
        d = Path(root) / "uui-python"
    try:
        # Remember which folders don't exist yet: when elevated, mkdir()
        # creates them as root, and a root-owned ~/.config would break
        # every other app the real user runs. Hand each new one back.
        missing = [p for p in (d, *d.parents) if not p.exists()]
        d.mkdir(parents=True, exist_ok=True)
        for p in missing:
            reclaim_ownership(p)
        return d
    except OSError:
        return None


def _exe_dir() -> Path:
    """Directory containing the actual running executable - not a temp
    extraction dir (PyInstaller's _MEIPASS, or a Nuitka onefile build's
    per-process cache dir), which would start over empty every run.
    PyInstaller onefile: sys.executable is the real binary. Nuitka
    onefile and unfrozen: sys.argv[0] (see _get_base_dir() above)."""
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        return Path(sys.executable).resolve().parent
    return Path(sys.argv[0]).resolve().parent


def _get_persistent_dir() -> Path:
    global PORTABLE_MODE
    exe_dir = _exe_dir()
    candidate = exe_dir / PORTABLE_DATA_DIR_NAME
    if candidate.is_dir() or (exe_dir / "portable.txt").is_file():
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_test"
            probe.write_text("")
            probe.unlink()
            reclaim_ownership(candidate)   # created by root if portable.txt triggered it
            PORTABLE_MODE = True
            return candidate
        except Exception:
            ignored()
    d = _user_data_dir()
    if d is not None:
        return d
    return exe_dir


BASE_DIR = _get_base_dir()
PERSISTENT_DIR = _get_persistent_dir()
# Errors the code deliberately carries on from (see errlog.py) are noted in
# errors.log next to the settings.
try:
    _errlog_set_file(PERSISTENT_DIR / "errors.log", chown=reclaim_ownership)
except Exception:
    pass

# Portable mode only: redirect every tempfile.mkdtemp()/mkstemp() call in
# the app into the portable folder (tempfile honours this global for any
# call that doesn't pass its own dir=, so no call site needs to change).
# Staging for large files then happens on whatever drive the app runs
# from - the trade-off portability asks for. Normal mode leaves the OS
# temp directory alone.
if PORTABLE_MODE:
    try:
        _portable_tmp = PERSISTENT_DIR / "tmp"
        _portable_tmp.mkdir(parents=True, exist_ok=True)
        tempfile.tempdir = str(_portable_tmp)
    except Exception:
        ignored()
TOOLS_DIR = BASE_DIR / "UUI4Windows" / "tools"


def _ventoy_version_key(name: str) -> tuple:
    """Sort key so ventoy-1.1.18 > ventoy-1.1.9 (plain string sorting gets
    that wrong). Names with no version sort lowest."""
    m = re.search(r"ventoy-(\d+(?:\.\d+)*)", name, re.IGNORECASE)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def _find_windows_ventoy_zip(tools_dir: Path) -> Optional[Path]:
    """Locate the bundled Ventoy-for-Windows zip - Ventoy's own, unmodified
    ventoy-<version>-windows.zip. If more than one is present, the highest
    version wins, so updating Ventoy is just a matter of dropping the new
    official zip into UUI4Windows/tools/."""
    matches = [m for m in tools_dir.glob("ventoy-*-windows.zip") if m.is_file()]
    return max(matches, key=lambda m: (_ventoy_version_key(m.name), m.name)) if matches else None


def _unpack_ventoy_tarball(tb: Path) -> Optional[Path]:
    """Unpack Ventoy's official ventoy-<version>-linux.tar.gz (kept in
    UUI4Linux/ exactly as downloaded) and return the extracted folder. Only
    needed when running from source: the build scripts unpack (and slim) it
    at build time, so a built binary never gets here. Goes next to the
    tarball, or - if that location is read-only - into the user's cache
    folder. It must be somewhere that can run programs: Ventoy's script
    runs its own tools and writes into its own folder."""
    m = re.match(r"(ventoy-\d+(?:\.\d+)*)-linux\.tar\.gz$", tb.name, re.IGNORECASE)
    if not m:
        return None
    dest_name = m.group(1)
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uui-python"
    for parent in (tb.parent, cache):
        target = parent / dest_name
        if (target / "Ventoy2Disk.sh").exists():
            return target
        tmp = parent / f".{dest_name}.extracting"
        try:
            parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir()
            with tarfile.open(tb, "r:gz") as tf:
                for member in tf.getmembers():
                    parts = Path(member.name).parts
                    # Ventoy's tarball has plain files/folders only; anything
                    # else (links, absolute paths, "..") means it isn't the
                    # real thing, so refuse rather than extract it.
                    if (member.name.startswith("/") or ".." in parts or not parts
                            or parts[0] != dest_name or not (member.isfile() or member.isdir())):
                        raise tarfile.TarError(f"unexpected entry {member.name!r}")
                if hasattr(tarfile, "data_filter"):
                    tf.extractall(tmp, filter="data")
                else:
                    tf.extractall(tmp)
            if not (tmp / dest_name / "Ventoy2Disk.sh").exists():
                raise tarfile.TarError("Ventoy2Disk.sh missing")
            shutil.rmtree(target, ignore_errors=True)
            (tmp / dest_name).rename(target)
            return target
        except (OSError, tarfile.TarError):
            continue
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return None


def _find_linux_ventoy_tarball(uui4linux_dir: Path) -> Optional[Path]:
    """Newest official ventoy-<version>-linux.tar.gz in UUI4Linux/, if any."""
    tars = [t for t in uui4linux_dir.glob("ventoy-*-linux.tar.gz") if t.is_file()]
    return max(tars, key=lambda t: (_ventoy_version_key(t.name), t.name), default=None)


def _find_linux_ventoy_dir(uui4linux_dir: Path, unpack: bool = True) -> Path:
    """Newest Ventoy-for-Linux under UUI4Linux/ (by version number): an
    extracted ventoy-<version> folder, or Ventoy's official, unmodified
    ventoy-<version>-linux.tar.gz when that is newer than any extracted
    folder (it gets unpacked on first use when running from source; built
    binaries ship it already unpacked and slimmed by the build script).
    Ventoy's own Ventoy2Disk.sh is run directly - no forked script.
    Pass unpack=False to only look (the Windows side never needs the Linux
    payload, so it must not pay for unpacking it). Falls back to a name
    that will fail gracefully later if nothing matches, rather than
    raising here."""
    dirs = [c for c in uui4linux_dir.glob("ventoy-*") if c.is_dir()]
    best_dir = max(dirs, key=lambda c: (_ventoy_version_key(c.name), c.name), default=None)
    best_tar = _find_linux_ventoy_tarball(uui4linux_dir)
    if best_tar and (not best_dir
                     or _ventoy_version_key(best_tar.name) > _ventoy_version_key(best_dir.name)):
        if not unpack:
            m = re.match(r"(ventoy-\d+(?:\.\d+)*)-linux\.tar\.gz$", best_tar.name, re.IGNORECASE)
            return uui4linux_dir / (m.group(1) if m else "ventoy-unknown")
        unpacked = _unpack_ventoy_tarball(best_tar)
        if unpacked:
            return unpacked
    if best_dir:
        return best_dir
    return uui4linux_dir / "ventoy-unknown"


def _find_linux_ventoy_script(vdir: Path) -> Path:
    """Ventoy's own Ventoy2Disk.sh; falls back to the old hand-modified
    UUI2Disk.sh so an older forked folder still works."""
    for name in ("Ventoy2Disk.sh", "UUI2Disk.sh"):
        if (vdir / name).exists():
            return vdir / name
    return vdir / "Ventoy2Disk.sh"


# ── Subprocess helpers ──────────────────────────────────────────────────
_WNOW = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0


def _clean_subprocess_env() -> Optional[dict]:
    """Restores (or removes) LD_LIBRARY_PATH for child processes when
    running as a compiled Linux binary, so subprocess calls to system
    tools (lsblk, udisksctl, parted, wipefs, Ventoy2Disk.sh, etc.) load the
    SYSTEM's shared libraries, not whatever the freezer bundled for the
    app's own interpreter.

    BUG FIXED HERE: this previously only checked sys.__compiled__ - a
    Nuitka-only attribute. UUI-Python's actual Linux build
    (build-manylinux2014-inner.sh) uses PyInstaller, which never sets
    __compiled__ at all - it sets sys.frozen/sys._MEIPASS instead. On the
    real shipped PyInstaller binary this check was therefore ALWAYS
    False and never fired: every subprocess call made through
    _check_output()/_run()/_popen() below inherited PyInstaller's own
    LD_LIBRARY_PATH override (pointed at the onefile bundle's temp
    extraction dir, _MEIPASS) completely unfiltered. Running lsblk
    against the bundle's shared libraries instead of the system's is
    exactly the kind of failure that shows up as list_drives() silently
    returning nothing - the whole lsblk call sits inside a bare
    try/except in list_drives()'s Linux branch, so a crash or bad output
    from lsblk there is swallowed rather than surfaced.

    PyInstaller specifically sets LD_LIBRARY_PATH_ORIG to whatever
    LD_LIBRARY_PATH held before it overrode it (documented upstream,
    exists for exactly this subprocess-calls-system-tools case) -
    restore that if present, rather than unsetting LD_LIBRARY_PATH
    outright, so a build environment that legitimately had its own
    LD_LIBRARY_PATH set beforehand doesn't lose it for child processes.
    Nuitka's onefile bootstrapper has no equivalent documented env var,
    so that branch still just unsets - that half of the original
    detection logic was fine, it just never ran for this project's
    actual PyInstaller-built Linux binary."""
    if IS_WINDOWS:
        return None
    is_pyinstaller = bool(getattr(sys, "frozen", False)) and hasattr(sys, "_MEIPASS")
    is_nuitka = bool(getattr(sys, "__compiled__", False))
    if not (is_pyinstaller or is_nuitka):
        return None
    env = os.environ.copy()
    if is_pyinstaller and "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def _with_clean_env(kw: dict) -> dict:
    if "env" not in kw:
        clean = _clean_subprocess_env()
        if clean is not None:
            kw["env"] = clean
    return kw


def _popen(cmd, **kw) -> subprocess.Popen:
    kw.setdefault("creationflags", _WNOW)
    kw = _with_clean_env(kw)
    return subprocess.Popen(cmd, **kw)


def _run(cmd, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("creationflags", _WNOW)
    kw = _with_clean_env(kw)
    return subprocess.run(cmd, **kw)


def _check_output(cmd, **kw) -> str:
    kw.setdefault("creationflags", _WNOW)
    kw = _with_clean_env(kw)
    return subprocess.check_output(cmd, **kw)


def is_elevated() -> bool:
    if IS_WINDOWS:
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0


# ── UUI/Ventoy status markers ───────────────────────────────────────────

# Organizing-folder names UUI-Python recognizes at a drive's root.
# UUI-Python itself writes/reads under "UUI/". YUMI Py - our other
# multiboot tool, and a Ventoy-based drop-in the same way UUI-Python is -
# uses "YUMI/" for the same purpose. A drive already prepared by either
# tool should be picked up as-is rather than only ever recognizing our
# own folder name; new/blank drives still default to "UUI/". UUI-Python's
# own folder name wins on a tie.
ORG_ROOT_NAMES = ("UUI", "YUMI")

def _find_existing_org_root(drive: Path) -> Optional[Path]:
    """Return whichever organizing folder already exists on this drive
    (UUI/ or YUMI/), or None if neither is present yet (e.g. a bare
    Ventoy install with no organizing folder at all)."""
    for name in ORG_ROOT_NAMES:
        candidate = drive / name
        if candidate.is_dir():
            return candidate
    return None

def uui_root(drive: Path) -> Path:
    existing = _find_existing_org_root(drive)
    return existing if existing is not None else drive / "UUI"


def has_uui_folder(drive: Path) -> bool:
    return _find_existing_org_root(drive) is not None


def probe_ventoy_bootloader(drive: Path, attempts: int = 1,
                            delay: float = 0.75) -> Optional[bool]:
    """Tri-state check for a Ventoy install on a mounted drive.

    True  - a non-empty <drive>/ventoy folder was read successfully.
    False - the drive root was read successfully and there is definitely no
            (or an empty) ventoy folder.
    None  - the answer could not be determined (drive asleep / not ready /
            transient I/O error on a USB-NVMe bridge, AV lock, ...).

    "I couldn't read it" is NOT the same as "it isn't there": a caller that
    is about to do something destructive must treat None as unknown, never
    as False. Only unreadable results are retried (with a growing delay); a
    definitive True/False returns immediately.
    """
    attempts = max(1, int(attempts))
    for i in range(attempts):
        try:
            root = {e.name.lower(): e for e in os.scandir(drive)}
        except OSError:
            root = None
        if root is not None:
            ent = root.get("ventoy")
            if ent is None:
                return False
            try:
                is_dir = ent.is_dir()
            except OSError:
                is_dir = None
            if is_dir is False:
                return False
            if is_dir:
                try:
                    inner = [x.name for x in os.scandir(drive / ent.name)]
                except OSError:
                    inner = None
                if inner is not None:
                    return bool(inner)
        if i < attempts - 1:
            time.sleep(delay * (i + 1))
    return None


# Last definite answer per mounted root, for a scan that can't read the drive
# (just plugged in, just prepared, busy). Dropped when the drive leaves the list
# (prune_ventoy_memory) and on a manual refresh.
_LAST_VENTOY: Dict[str, bool] = {}


def has_ventoy_bootloader(drive: Path) -> bool:
    # UI/scan helper: two quick looks. If the drive still can't be read, the last
    # definite answer for it stands, so a busy drive doesn't flicker to "not
    # prepared". Never used for anything destructive:
    # run_prepare() decides through resolve_prepare_mode(), which re-probes.
    key = str(drive)
    state = probe_ventoy_bootloader(drive, attempts=2, delay=0.25)
    if state is None:
        return _LAST_VENTOY.get(key, False)
    _LAST_VENTOY[key] = state
    return state


def forget_ventoy_memory() -> None:
    _LAST_VENTOY.clear()


def prune_ventoy_memory(present_roots) -> None:
    keep = {str(r) for r in present_roots if r}
    for k in list(_LAST_VENTOY):
        if k not in keep:
            _LAST_VENTOY.pop(k, None)


def resolve_prepare_mode_ex(drive: Path, requested: str) -> Tuple[str, Optional[bool]]:
    """Decide what run_prepare() may do to a drive whose files are readable.
    Returns (mode, probe) where mode is "update", "install" or "abort" and
    probe is the raw probe result (True found / False definitely absent /
    None unreadable) so the caller can log what it saw.

    SAFETY RULE: a request for "update" can never become "install". Update is
    the only mode the user was told leaves their data alone (the GUI shows no
    erase confirmation for it), so if Ventoy can't be positively found again
    at execution time we stop instead of falling through to a fresh install,
    which repartitions and erases the drive. (A transient failed read of
    <drive>\\ventoy used to turn an update into a silent full wipe.)

    A request for "install" has already been through the erase confirmation;
    it is still downgraded to the non-destructive update when Ventoy is found
    on the drive.
    """
    state = probe_ventoy_bootloader(drive, attempts=4)
    if state:
        return "update", state
    if requested == "update":
        return "abort", state
    return "install", state


def resolve_prepare_mode(drive: Path, requested: str) -> str:
    return resolve_prepare_mode_ex(drive, requested)[0]


def ventoy_json_path(drive: Path) -> Path:
    v = drive / "ventoy" / "ventoy.json"
    if v.parent.exists():
        return v
    return uui_root(drive) / "ventoy.json"


def drive_status(drive: Path) -> dict:
    vt = has_ventoy_bootloader(drive)
    org_dir = _find_existing_org_root(drive)
    uui_is_dir = org_dir is not None
    uui_nonempty = False
    if uui_is_dir:
        try:
            uui_nonempty = any(org_dir.iterdir())
        except OSError:
            ignored()
    return {
        "has_ventoy": vt,
        "has_uui": uui_is_dir,
        # Name of the organizing folder actually found on disk ("UUI",
        # "YUMI"), or None if neither exists yet (bare Ventoy / brand
        # new drive). Purely informational - uui_root() does its own
        # lookup.
        "org_root": org_dir.name if org_dir is not None else None,
        "prepared": vt,
        "can_update": uui_nonempty or vt,
    }


def _safe_drive_status(root: Path) -> dict:
    try:
        return drive_status(root)
    except Exception:
        return {"prepared": False, "can_update": False,
                "has_ventoy": False, "has_uui": False, "org_root": None}


def _disk_usage(path: str) -> Tuple[float, float]:
    try:
        s = shutil.disk_usage(path)
        return round(s.used / 1024**3, 2), round(s.total / 1024**3, 2)
    except Exception:
        return 0, 0


# ── Windows-system detection ────────────────────────────────────────────
# A drive that holds a Windows installation (the running system drive, a
# second internal Windows disk, a Windows To Go stick, a drive pulled from
# another PC) is never offered as a target: Prepare/Wipe on it could destroy
# an operating system. Detection is by content - a Windows\\System32 folder
# with the kernel/boot loader or the registry "config" folder in it - not by
# drive letter or label, so it also catches a Windows disk that is not C:.

def _system_drive_letter() -> str:
    """The Windows system drive as "C:". %SystemDrive% already includes the
    colon, so one must not be appended (that gave "C::", which matched no
    drive and let the system drive slip through every exclusion)."""
    raw = (os.environ.get("SystemDrive") or "C:").strip().rstrip("\\").rstrip(":").upper()
    return (raw[:1] or "C") + ":"


_WINDOWS_SYSTEM_FILES = {"ntoskrnl.exe", "winload.exe", "winload.efi", "config"}


def _child_ci(parent: str, name: str) -> Optional[str]:
    """Path of the entry called `name` inside `parent`, ignoring case (NTFS
    is case-insensitive, but a Linux mount of it may not behave that way)."""
    direct = os.path.join(parent, name)
    if os.path.exists(direct):
        return direct
    try:
        with os.scandir(parent) as it:
            for e in it:
                if e.name.lower() == name.lower():
                    return e.path
    except OSError:
        ignored()
    return None


def has_windows_system(root) -> bool:
    """True if the mounted filesystem at `root` contains a Windows system
    (Windows\\System32 holding ntoskrnl.exe, winload.* or the config
    folder). If Windows\\System32 exists but can't be read, that counts as
    Windows: for a safety check, "can't tell" should hide the drive."""
    try:
        win = _child_ci(str(root), "Windows")
        if not win or not os.path.isdir(win):
            return False
        sys32 = _child_ci(win, "System32")
        if not sys32 or not os.path.isdir(sys32):
            return False
    except OSError:
        return False
    try:
        with os.scandir(sys32) as it:
            return any(e.name.lower() in _WINDOWS_SYSTEM_FILES for e in it)
    except OSError:
        return True


# A disk holding Windows is left out of the drive list (Windows host:
# _windows_systems_among; Linux: _linux_disk_has_windows) - it is almost always a
# computer's own disk. A file named ALLOWERASE (any letter case, ".txt" too) in the
# top folder of any volume on that disk lists it again, for reusing a Windows To Go
# stick or an old Windows disk on purpose. Erasing it still means typing ERASE (the
# installed Windows is a strong finding, see oscheck). It never applies to the disk
# the running system is on.
ALLOW_ERASE_MARKERS = ("allowerase", "allowerase.txt")


def has_allow_erase_marker(root) -> bool:
    """True if the top folder of the mounted volume at `root` has an ALLOWERASE file."""
    if not root:
        return False
    try:
        with os.scandir(str(root)) as it:
            return any(e.name.lower() in ALLOW_ERASE_MARKERS and e.is_file() for e in it)
    except OSError:
        return False


# ── Windows drive listing ───────────────────────────────────────────────

def _windows_disk_num_map() -> Dict[str, str]:
    disk_num_map: Dict[str, str] = {}
    try:
        assoc_out = _check_output(
            ["wmic", "path", "Win32_LogicalDiskToPartition", "get",
             "Antecedent,Dependent"],
            text=True, errors="replace", timeout=8,
        )
        for aline in assoc_out.splitlines():
            dm = re.search(r"Disk #(\d+)", aline, re.IGNORECASE)
            lm = re.search(r'LogicalDisk\.DeviceID="([A-Z]:)"', aline, re.IGNORECASE)
            if dm and lm:
                disk_num_map[lm.group(1).upper()] = dm.group(1)
    except Exception:
        ignored()
    return disk_num_map


# GetDriveType() / Win32_LogicalDisk.DriveType: 5 = CD/DVD (also an ISO that
# Explorer mounted), 4 = network share, 6 = RAM disk. None of these can be
# prepared, and a CD drive's device number would read as "Disk 0".
_WIN_NEVER_TARGET_TYPES = {"4", "5", "6"}


# Items an OS or file system creates by itself in a drive's top folder. A drive
# holding only these is empty as far as its owner is concerned.
SYSTEM_ROOT_ITEMS = frozenset({
    "system volume information", "$recycle.bin", "recycler", "recycled",
    "lost+found", ".trashes", ".fseventsd", ".spotlight-v100", ".temporaryitems",
    ".documentrevisions-v100", ".ds_store", "._.ds_store", "desktop.ini",
    "thumbs.db", ".metadata_never_index", ".apdisk",
})


def root_has_user_files(path) -> Optional[bool]:
    """Whether a mounted drive's top folder holds anything besides what Windows,
    macOS or Linux put there by themselves (System Volume Information,
    $RECYCLE.BIN, lost+found, .Trashes, .Trash-1000, ...). None if it can't be
    read. A freshly formatted drive is False however much space its file system
    reports as used."""
    try:
        with os.scandir(str(path)) as it:
            for e in it:
                n = e.name.lower()
                if n in SYSTEM_ROOT_ITEMS or n.startswith((".trash-", "._")):
                    continue
                return True
        return False
    except (OSError, ValueError, TypeError):
        return None


def _win_root_is_dir(root: Path) -> bool:
    """Path.is_dir() that never raises. On Python 3.9-3.12 pathlib re-raises
    the error Windows gives for a blank (RAW) volume - "The volume does not
    contain a recognized file system" - and that one exception used to abort
    the whole drive scan, so every drive came back as "No readable filesystem".
    """
    try:
        return os.path.isdir(str(root))
    except (OSError, ValueError):
        return False


def _win_drive_type(dev_id: str) -> str:
    try:
        import ctypes
        return str(ctypes.windll.kernel32.GetDriveTypeW(dev_id.rstrip("\\") + "\\"))
    except Exception:
        return ""


def _append_windows_drive_safe(*args, **kwargs) -> None:
    """_append_windows_drive(), but a drive that can't be read is skipped
    instead of failing the scan of every other drive."""
    try:
        _append_windows_drive(*args, **kwargs)
    except Exception:
        ignored()


def _append_windows_drive(
    drives: List[dict], seen: Set[str], disk_num_map: Dict[str, str],
    dev_id: str, label: str, fs: str, size: int, free: int,
    drive_type: str = "", all_drives: bool = False,
) -> None:
    if not dev_id.endswith(":"):
        return
    key = dev_id.upper()
    if key in seen:
        return
    if str(drive_type) in _WIN_NEVER_TARGET_TYPES:
        return
    root = Path(dev_id + "\\")
    if not _win_root_is_dir(root):
        return
    removable = drive_type == "2"
    if not all_drives and not removable:
        return
    sys_drive = _system_drive_letter()
    script_drive = str(BASE_DIR.resolve())[0].upper() + ":"
    if key in (sys_drive, script_drive):
        return
    seen.add(key)
    drives.append({
        "path": dev_id + "\\",
        "label": (label or dev_id).strip(),
        "fs": (fs or "?").strip(),
        "total_gb": round(size / 1024**3, 1) if size else 0,
        "used_gb": round((size - free) / 1024**3, 1) if size else 0,
        "device": dev_id,
        "disk_num": disk_num_map.get(key, ""),
        "mounted": True,
        "drive_type": drive_type,
        "removable": removable,
        **_safe_drive_status(root),
    })


# What the drive scan's single PowerShell call also fetched for the checks that
# run right after it (letter -> disk map, attached VHDs, physical disks). Used
# only while fresh, so a later standalone call still asks Windows itself.
_SCAN_EXTRAS: dict = {}
_SCAN_EXTRAS_TTL = 5.0


def _as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _store_scan_extras(payload: dict) -> None:
    global _SCAN_EXTRAS
    ex: dict = {"t": time.monotonic()}
    if payload.get("PartsOk"):
        m = {}
        for row in _as_list(payload.get("Parts")):
            if isinstance(row, dict):
                letter = str(row.get("DriveLetter") or "").strip().upper()
                if letter and row.get("DiskNumber") is not None:
                    m[f"{letter}:"] = str(row.get("DiskNumber"))
        ex["letter_disk"] = m
    if payload.get("VirtOk"):
        ex["virt"] = {str(n) for n in _as_list(payload.get("Virt")) if str(n).isdigit()}
    if payload.get("RawOk"):
        ex["raw"] = [r for r in _as_list(payload.get("Raw")) if isinstance(r, dict)]
    _SCAN_EXTRAS = ex


def _scan_extra(name: str):
    ex = _SCAN_EXTRAS
    if name in ex and time.monotonic() - ex.get("t", 0) < _SCAN_EXTRAS_TTL:
        return ex[name]
    return None


def _list_drives_windows_ps(all_drives: bool = False) -> List[dict]:
    script = (
        "$disks = Get-CimInstance Win32_LogicalDisk | "
        "Select-Object DeviceID,VolumeName,FileSystem,Size,FreeSpace,DriveType;"
        "$assoc = Get-CimInstance Win32_LogicalDiskToPartition | "
        "Select-Object "
        "@{n='PartitionId';e={$_.Antecedent.DeviceID}},"
        "@{n='DriveLetter';e={$_.Dependent.DeviceID}};"
        # Extras for the checks that follow in the same scan (see _SCAN_EXTRAS), so
        # one scan starts PowerShell once instead of four times. Each is optional.
        "$parts=$null; try { $parts=@(Get-Partition -ErrorAction Stop | "
        "Where-Object { $_.DriveLetter } | Select-Object "
        "@{n='DriveLetter';e={[string]$_.DriveLetter}},DiskNumber) } catch {};"
        "$virt=$null; try { $virt=@(Get-CimInstance -Namespace root/Microsoft/Windows/Storage "
        "-ClassName MSFT_Disk -ErrorAction Stop | Where-Object { $_.BusType -eq 15 } | "
        "ForEach-Object { [int]$_.Number }) } catch {};"
        "$rawd=$null; try { $rawd=@(Get-CimInstance Win32_DiskDrive -ErrorAction Stop | "
        "Select-Object Index,Size,Partitions,InterfaceType) } catch {};"
        "[PSCustomObject]@{Disks=$disks; Assoc=$assoc; Parts=$parts; PartsOk=($parts -ne $null); "
        "Virt=$virt; VirtOk=($virt -ne $null); Raw=$rawd; RawOk=($rawd -ne $null)} "
        "| ConvertTo-Json -Compress -Depth 4"
    )
    out = _check_output(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        text=True, errors="replace", timeout=15,
    ).strip()
    if not out:
        return []
    payload = json.loads(out)
    _store_scan_extras(payload)
    raw = payload.get("Disks") or []
    if isinstance(raw, dict):
        raw = [raw]
    assoc = payload.get("Assoc") or []
    if isinstance(assoc, dict):
        assoc = [assoc]

    disk_num_map: Dict[str, str] = {}
    for a in assoc:
        partition_id = str(a.get("PartitionId") or "")
        letter = str(a.get("DriveLetter") or "").strip().upper()
        dm = re.search(r"Disk #(\d+)", partition_id, re.IGNORECASE)
        if dm and letter.endswith(":"):
            disk_num_map[letter] = dm.group(1)

    if assoc and not disk_num_map:
        disk_num_map = _windows_disk_num_map()

    drives: List[dict] = []
    seen: Set[str] = set()
    for d in raw:
        dev_id = (d.get("DeviceID") or "").strip()
        drive_type = str(d.get("DriveType") if d.get("DriveType") is not None else "")
        label = (d.get("VolumeName") or "").strip()
        fs = (d.get("FileSystem") or "?").strip()
        try:
            size = int(d.get("Size") or 0)
            free = int(d.get("FreeSpace") or 0)
        except (TypeError, ValueError):
            size, free = 0, 0
        _append_windows_drive_safe(drives, seen, disk_num_map, dev_id, label, fs,
                                    size, free, drive_type, all_drives)
    return drives


def _list_drives_windows_wmic(all_drives: bool = False) -> List[dict]:
    out = _check_output(
        ["wmic", "logicaldisk", "get",
         "DeviceID,VolumeName,FileSystem,Size,FreeSpace,DriveType"],
        text=True, errors="replace", timeout=8,
    )
    disk_num_map = _windows_disk_num_map()
    drives: List[dict] = []
    seen: Set[str] = set()
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) < 2:
        return drives
    headers = lines[0].split()
    col = {name: idx for idx, name in enumerate(headers)}

    def col_val(parts: List[str], name: str, default: str = "") -> str:
        idx = col.get(name)
        if idx is None or idx >= len(parts):
            return default
        return parts[idx]

    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 3 or not parts[0].endswith(":"):
            continue
        dev_id = parts[0]
        try:
            if "DriveType" in col:
                drive_type = col_val(parts, "DriveType", "")
                fs = col_val(parts, "FileSystem", "?")
                free = int(col_val(parts, "FreeSpace", "0") or "0")
                size = int(col_val(parts, "Size", "0") or "0")
                label = col_val(parts, "VolumeName", "")
            else:
                drive_type = parts[1] if len(parts) > 5 else ""
                fs = parts[2] if len(parts) > 2 else "?"
                free = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
                size = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                label = parts[5] if len(parts) > 5 else ""
        except ValueError:
            continue
        _append_windows_drive_safe(drives, seen, disk_num_map, dev_id, label, fs,
                                    size, free, drive_type, all_drives)
    return drives


def _list_drives_windows_letters(all_drives: bool = False) -> List[dict]:
    disk_num_map = _windows_disk_num_map()
    drives: List[dict] = []
    seen: Set[str] = set()
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        dev_id = f"{letter}:"
        root = Path(dev_id + "\\")
        if not _win_root_is_dir(root):
            continue
        try:
            usage = shutil.disk_usage(root)
            size, free = usage.total, usage.free
        except OSError:
            size, free = 0, 0
        _append_windows_drive_safe(drives, seen, disk_num_map, dev_id, letter, "?",
                                    size, free, drive_type=_win_drive_type(dev_id),
                                    all_drives=all_drives)
    return drives


def _windows_letter_to_disk_map() -> Dict[str, str]:
    """{"C:": "0", "F:": "2", ...}: which physical disk each lettered volume
    is on. [string] cast because ConvertTo-Json renders a bare [char] as its
    numeric code (67, not "C")."""
    cached = _scan_extra("letter_disk")
    if cached:
        return dict(cached)
    out_map: Dict[str, str] = {}
    try:
        script = (
            "Get-Partition | Where-Object { $_.DriveLetter } | "
            "Select-Object @{n='DriveLetter';e={[string]$_.DriveLetter}},DiskNumber | "
            "ConvertTo-Json -Compress"
        )
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=8,
        ).strip()
        if out:
            payload = json.loads(out)
            if isinstance(payload, dict):
                payload = [payload]
            for row in payload:
                letter = str(row.get("DriveLetter") or "").strip().upper()
                if letter:
                    out_map[f"{letter}:"] = str(row.get("DiskNumber"))
    except Exception:
        ignored()
    if not out_map:
        out_map = _windows_disk_num_map()
    return out_map


# Fail safe: the Windows check runs on every refresh, and while DISM or a big
# copy keeps the disks busy a PowerShell lookup can time out or a folder read
# can hiccup. Before, any of that listed the Windows disk (its EFI partition as
# a "raw" disk, or the Windows volume itself without a disk number). Now:
#   * a volume once seen holding Windows stays hidden for the session while
#     the same volume (letter + label + size) is attached;
#   * the last good letter -> disk map is reused when a lookup comes back empty;
#   * if a Windows volume's disk still can't be told, the raw-disk scan is
#     skipped for that refresh (its other partitions can't slip in that way);
#   * if the check fails outright, the last result is reused.
_WIN_SEEN: Dict[tuple, str] = {}           # volume identity -> disk number ("" unknown)
_LAST_LETTER_DISK: Dict[str, str] = {}
_LAST_WIN_RESULT: Tuple[Set[str], Set[str]] = (set(), set())


def forget_session_memory() -> None:
    """Manual refresh: drop what the checks remember between scans - Windows
    volumes seen, the last letter -> disk map and result, and automounts that
    failed - so the next scan looks at every disk afresh."""
    global _LAST_LETTER_DISK, _LAST_WIN_RESULT
    _WIN_SEEN.clear()
    _LAST_LETTER_DISK = {}
    _LAST_WIN_RESULT = (set(), set())
    _failed_automount.clear()
    _LAST_VENTOY.clear()


def _win_vol_key(d: dict) -> tuple:
    return ((d.get("device") or "").rstrip("\\").upper(),
            (d.get("label") or "").strip(), d.get("total_gb") or 0)


def _windows_systems_among(candidates: List[dict]) -> Tuple[Set[str], Set[str], bool]:
    """(drive letters, physical disk numbers, unsure) that hold a Windows
    system: the running system drive plus any candidate volume that has one.
    Every other volume on such a disk (its data/recovery partitions) goes with
    it. `unsure` is True when a Windows volume's disk number couldn't be found
    - the caller then skips the raw-disk scan."""
    global _LAST_LETTER_DISK
    sys_drive = _system_drive_letter()
    letter_disk = _windows_letter_to_disk_map()
    if letter_disk:
        _LAST_LETTER_DISK = dict(letter_disk)
    else:
        letter_disk = dict(_LAST_LETTER_DISK)
    for d in candidates:
        letter = (d.get("device") or "").rstrip("\\").upper()
        if d.get("disk_num") and letter:
            letter_disk.setdefault(letter, str(d["disk_num"]))

    win_letters = {sys_drive}
    for d in candidates:
        letter = (d.get("device") or "").rstrip("\\").upper()
        if not (len(letter) == 2 and letter.endswith(":")):
            continue
        key = _win_vol_key(d)
        if key in _WIN_SEEN or has_windows_system(Path(letter + "\\")):
            win_letters.add(letter)
            num = letter_disk.get(letter) or str(d.get("disk_num") or "") or _WIN_SEEN.get(key, "")
            _WIN_SEEN[key] = num
            if num:
                letter_disk.setdefault(letter, num)
    win_disks = {letter_disk[l] for l in win_letters if letter_disk.get(l)}
    unsure = any(not letter_disk.get(l) for l in win_letters if l != sys_drive)
    # ALLOWERASE on any volume of a Windows disk lists it again - but never the
    # disk the running Windows is on, and only when we know which disk that is.
    sys_disk = letter_disk.get(sys_drive)
    if sys_disk:
        allowed = {n for l, n in letter_disk.items()
                   if n in win_disks and n != sys_disk
                   and has_allow_erase_marker(Path(l + "\\"))}
        if allowed:
            win_disks -= allowed
            win_letters = {l for l in win_letters if letter_disk.get(l) not in allowed}
    return win_letters, win_disks, unsure


def _dedupe_by_disk(drives: List[dict]) -> List[dict]:
    EFI_LABELS = {"VTOYEFI", "EFI", "ESP"}

    by_disk: Dict[str, List[dict]] = {}
    no_disk: List[dict] = []
    order: List[str] = []
    for d in drives:
        dnum = d.get("disk_num", "")
        if not dnum:
            no_disk.append(d)
            continue
        if dnum not in by_disk:
            by_disk[dnum] = []
            order.append(dnum)
        by_disk[dnum].append(d)

    def _is_efi(d: dict) -> bool:
        return (d.get("label") or "").strip().upper() in EFI_LABELS

    def _rank(d: dict) -> tuple:
        return (
            0 if _is_efi(d) else 1,
            1 if (d.get("has_uui") or d.get("has_ventoy")) else 0,
            d.get("total_gb", 0) or 0,
        )

    result: List[dict] = []
    for dnum in order:
        parts = by_disk[dnum]
        best = max(parts, key=_rank)
        letters = [(p.get("device") or p.get("path", "")).rstrip("\\")
                   for p in parts if p.get("device") or p.get("path")]
        best = dict(best)
        best["letters"] = letters or [best.get("device", "")]
        result.append(best)
    result.extend(no_disk)
    return result


def _list_windows_raw_disks(all_drives: bool = False,
                             covered_disk_nums: Optional[Set[str]] = None) -> List[dict]:
    covered_disk_nums = covered_disk_nums or set()
    payload = _scan_extra("raw")
    if payload is None:
        script = (
            "Get-CimInstance Win32_DiskDrive | "
            "Select-Object Index,Size,Partitions,InterfaceType | "
            "ConvertTo-Json -Compress"
        )
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=10,
        ).strip()
        if not out:
            return []
        payload = json.loads(out)
        if isinstance(payload, dict):
            payload = [payload]

    drives: List[dict] = []
    for disk in payload:
        try:
            idx = disk.get("Index")
            size = int(disk.get("Size") or 0)
            partitions = int(disk.get("Partitions") or 0)
        except (TypeError, ValueError):
            continue
        if idx is None or size <= 0:
            continue
        if str(idx) in covered_disk_nums:
            continue
        removable = str(disk.get("InterfaceType") or "").strip().upper() == "USB"
        if not all_drives and not removable:
            continue
        drives.append({
            "label": f"Disk {idx}",
            "fs": "RAW",
            "total_gb": round(size / 1024**3, 1),
            "used_gb": 0,
            "device": f"\\\\.\\PhysicalDrive{idx}",
            "phys_drive": int(idx),
            "disk_num": str(idx),
            "letters": [],
            "mounted": False,
            "removable": removable,
            "unformatted": True,
            "has_partition_table": partitions > 0,
            "has_uui": False,
            "has_ventoy": False,
            "org_root": None,
            "prepared": False,
        })
    return drives


_WIN_DISK_PS_QUERY = (
    "$d = Get-CimInstance Win32_DiskDrive -Filter \"Index=$idx\"; "
    "if ($d) { "
    "$m = $null; "
    "try { $m = Get-CimInstance -Namespace root/Microsoft/Windows/Storage "
    "-ClassName MSFT_Disk -Filter \"Number=$idx\" -ErrorAction Stop } catch {}; "
    "[pscustomobject]@{ Index=$d.Index; Model=$d.Model; SerialNumber=$d.SerialNumber; "
    "Size=$d.Size; InterfaceType=$d.InterfaceType; MediaType=$d.MediaType; "
    "Partitions=$d.Partitions; Signature=$d.Signature; BusType=$m.BusType; "
    "IsBoot=$m.IsBoot; IsSystem=$m.IsSystem; Guid=$m.Guid; MSignature=$m.Signature } "
    "| ConvertTo-Json -Compress }"
)


def _parse_win_disk_json(d: dict) -> dict:
    """Normalise the JSON from _WIN_DISK_PS_QUERY. Keeps the original keys
    (model/serial/size_gb/interface/partitions) and adds size_bytes, bus (from
    MSFT_Disk, which sees a UASP USB SSD as USB where Win32_DiskDrive says
    SCSI), signature (MBR signature or GPT GUID) and is_boot/is_system
    (True/False, or None when MSFT_Disk wasn't available)."""
    from . import winnative
    size = int(d.get("Size") or 0)
    try:
        sig = int(d.get("MSignature") or d.get("Signature") or 0)
    except (TypeError, ValueError):
        sig = 0
    guid = str(d.get("Guid") or "").strip().strip("{}").lower()

    def _tri(v):
        return None if v is None else bool(v)

    return {
        "model": (d.get("Model") or "").strip(),
        "serial": (d.get("SerialNumber") or "").strip(),
        "size_gb": round(size / 1024**3, 1),
        "size_bytes": size,
        "interface": (d.get("InterfaceType") or "").strip(),
        "partitions": int(d.get("Partitions") or 0),
        "bus": winnative.bus_name(d.get("BusType")),
        "signature": (f"{sig:08x}" if sig else guid),
        "is_boot": _tri(d.get("IsBoot")),
        "is_system": _tri(d.get("IsSystem")),
        "src": "wmi",
    }


def _windows_disk_identity_by_index(disk_num: int) -> Optional[dict]:
    """Fresh live snapshot of a physical disk's identity (model, serial, size,
    bus, disk signature, partition count), re-queried at the last possible
    moment before a destructive write rather than trusted from an earlier
    scan that may now be stale. Read natively through IOCTLs first (no
    PowerShell process - see winnative.py); the PowerShell/WMI query is the
    fallback when the disk can't be opened that way. Returns None if the disk
    can't be found/queried - callers must treat that as "can't verify, don't
    proceed", not "skip the check"."""
    from . import winnative
    native = winnative.identity_native(disk_num)
    if native is not None:
        return native
    script = f"$idx = {int(disk_num)}; " + _WIN_DISK_PS_QUERY
    try:
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=10,
        ).strip()
    except Exception:
        return None
    if not out:
        return None
    try:
        d = json.loads(out)
        if isinstance(d, list):
            d = d[0] if d else {}
        return _parse_win_disk_json(d)
    except Exception:
        return None


def _windows_disk_identity_by_letter(letter: str) -> Tuple[Optional[int], Optional[dict]]:
    """Resolves a drive letter to its physical disk number AND identity. The
    letter -> disk step is a single IOCTL on the volume (no process spawn);
    only if that fails does it fall back to ONE PowerShell spawn
    (Win32_LogicalDiskToPartition + Win32_DiskDrive + MSFT_Disk). Always a
    fresh live lookup - never trusts a disk number captured at an earlier
    scan. Returns (disk_num, identity); either may be None."""
    from . import winnative
    letter = letter.rstrip("\\").upper()
    if not letter.endswith(":"):
        letter += ":"
    if not re.fullmatch(r"[A-Z]:", letter):
        return None, None
    if winnative.NATIVE_IDENTITY:
        num = winnative.letter_disk_num(letter)
        if num and str(num).isdigit():
            ident = _windows_disk_identity_by_index(int(num))
            if ident is not None:
                return int(num), ident
    script = (
        f"$assoc = Get-CimInstance -Query \"ASSOCIATORS OF {{Win32_LogicalDisk.DeviceID='{letter}'}} "
        "WHERE AssocClass=Win32_LogicalDiskToPartition\" | Select-Object -First 1 DiskIndex; "
        "if ($assoc) { $idx = $assoc.DiskIndex; " + _WIN_DISK_PS_QUERY + " }"
    )
    try:
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=10,
        ).strip()
    except Exception:
        return None, None
    if not out:
        return None, None
    try:
        d = json.loads(out)
        if isinstance(d, list):
            d = d[0] if d else {}
        return int(d.get("Index")), _parse_win_disk_json(d)
    except Exception:
        return None, None


def verify_windows_phys_drive(phys_drive: int, expected_gb: float,
                               expected_serial: str = "",
                               expected_has_partitions: bool = False,
                               ) -> Tuple[bool, str]:
    """Last-second safety check before writing to a disk via /PhyDrive:N.
    Re-queries the disk right before the write and refuses to proceed
    unless it still looks like the same disk the user selected - physical
    disk numbers can shift if a drive is unplugged/replugged between
    selection and the actual write. Returns (ok, reason_if_not_ok).
    """
    identity = _windows_disk_identity_by_index(phys_drive)
    if identity is None:
        return False, f"Disk {phys_drive} was not found - it may have been unplugged or renumbered."

    current_has_partitions = identity["partitions"] != 0
    if current_has_partitions != expected_has_partitions:
        return False, (f"Disk {phys_drive} now "
                        f"{'has' if current_has_partitions else 'has no'} partition(s) "
                        f"(it {'had none' if not expected_has_partitions else 'had a partition table'} "
                        f"when you selected it) - it no longer looks like the same disk. "
                        f"Refresh the drive list and try again.")
    if expected_serial and identity["serial"] and identity["serial"] != expected_serial:
        return False, (f"Disk {phys_drive}'s serial number no longer matches the drive you "
                        f"selected - the disk numbering has shifted. "
                        f"Refresh the drive list and try again.")
    if expected_gb and identity["size_gb"] and abs(identity["size_gb"] - expected_gb) > max(0.5, expected_gb * 0.05):
        return False, (f"Disk {phys_drive} is {identity['size_gb']:.1f} GB, but the disk you "
                        f"selected was {expected_gb:.1f} GB - the disk numbering may have "
                        f"shifted. Refresh the drive list and try again.")
    return True, ""


_windows_protected_disk_nums_cache: Optional[Set[str]] = None


def _windows_protected_disk_nums() -> Set[str]:
    """Disk numbers that must never be offered as a target: the Windows
    system drive and whatever drive UUI-Python itself is running from."""
    global _windows_protected_disk_nums_cache
    if _windows_protected_disk_nums_cache:
        return _windows_protected_disk_nums_cache

    sys_drive = _system_drive_letter()
    script_drive = str(BASE_DIR.resolve())[0].upper() + ":"
    wanted = {sys_drive, script_drive}
    protected: Set[str] = set()
    try:
        script = (
            "Get-Partition | Where-Object { $_.DriveLetter } | "
            "Select-Object DriveLetter,DiskNumber | ConvertTo-Json -Compress"
        )
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=8,
        ).strip()
        if out:
            payload = json.loads(out)
            if isinstance(payload, dict):
                payload = [payload]
            for row in payload:
                letter = str(row.get("DriveLetter") or "").strip().upper()
                if letter and f"{letter}:" in wanted:
                    protected.add(str(row.get("DiskNumber")))
    except Exception:
        ignored()
    if not protected:
        try:
            disk_num_map = _windows_disk_num_map()
            protected = {disk_num_map[k] for k in wanted if k in disk_num_map}
        except Exception:
            ignored()

    if protected:
        _windows_protected_disk_nums_cache = protected
    return protected


# Letters UUI itself has in use right now (the VHD it is filling, the ISO it
# mounted). wintogo registers them so a drive refresh in the middle of an
# install never offers them as targets.
_BUSY_LETTERS: Set[str] = set()


def mark_busy_letter(letter: Optional[str]) -> None:
    if letter:
        _BUSY_LETTERS.add(letter.strip().rstrip(":\\").upper()[:1] + ":")


def unmark_busy_letter(letter: Optional[str]) -> None:
    if letter:
        _BUSY_LETTERS.discard(letter.strip().rstrip(":\\").upper()[:1] + ":")


def _windows_virtual_disk_nums() -> Set[str]:
    """Disk numbers of file-backed virtual disks (attached .vhd / .vhdx, bus
    type 15). They are images sitting on another drive, never a USB target -
    and Windows-on-VHD attaches one while it installs, so without this a drive
    refresh mid-install listed the half-filled VHD as a drive. Not cached:
    virtual disks come and go (the drive scan's own result is reused)."""
    cached = _scan_extra("virt")
    if cached is not None:
        return set(cached)
    try:
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-CimInstance -Namespace root/Microsoft/Windows/Storage "
             "-ClassName MSFT_Disk | Where-Object { $_.BusType -eq 15 } | "
             "ForEach-Object { $_.Number }"],
            text=True, errors="replace", timeout=8,
        )
    except Exception:
        return set()
    return {ln.strip() for ln in (out or "").splitlines() if ln.strip().isdigit()}


# ── Linux drive listing ─────────────────────────────────────────────────

_script_dev_mnt_cache: Optional[Tuple[str, str]] = None


def _script_device_and_mount() -> Tuple[str, str]:
    """The block device/mountpoint backing the running script itself, so
    list_drives() can exclude it (never let the user pick the drive
    UUI-Python is currently running from). Cached for the life of the
    process, since it can't change during a single run."""
    global _script_dev_mnt_cache
    if _script_dev_mnt_cache is not None:
        return _script_dev_mnt_cache
    script_dev, script_mnt = "", ""
    try:
        mp_out = _check_output(
            ["df", "--output=source,target", str(BASE_DIR)],
            text=True, timeout=3,
        ).splitlines()
        if len(mp_out) >= 2:
            parts = mp_out[1].strip().split()
            if len(parts) >= 2:
                script_dev = parts[0].strip()
                script_mnt = parts[1].strip().rstrip("/")
    except Exception:
        ignored()
    _script_dev_mnt_cache = (script_dev, script_mnt)
    return _script_dev_mnt_cache


def _mountpoint_for_device(dev: str) -> str:
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == dev:
                    return parts[1]
    except OSError:
        ignored()
    return ""


# Resolves a drive-letter string (Windows, e.g. "F:") or a Linux device
# path (e.g. "/dev/sdb1") to an actual mounted directory Path. Called as
# drives.drive_root() from install.py/prepare.py/uui_py.py.

_temp_mounts: Dict[str, str] = {}


def drive_root(path_or_dev: str, readonly: bool = False) -> Optional[Path]:
    p = Path(path_or_dev)
    try:
        is_dir = p.is_dir()
    except OSError:
        # Raw/unformatted physical disks (e.g. \\.\PhysicalDrive3) have no
        # filesystem to stat - Windows can raise PermissionError here
        # instead of just returning False. Treat that the same as "not a
        # directory" rather than letting it propagate and abort whatever
        # Tkinter callback called this before it could do anything useful.
        is_dir = False
    if is_dir:
        return p
    if not str(p).startswith("/dev/"):
        return None
    # 1. Already mounted - check /proc/mounts for the device and its partitions
    for candidate in (str(p), str(p) + "1", str(p) + "p1"):
        mnt = _mountpoint_for_device(candidate)
        if mnt:
            mp = Path(mnt)
            if mp.is_dir():
                return mp
    # 2. Check for our persistent named mount left by run_prepare
    for suffix in ("1", "p1", ""):
        devname = Path(str(p) + suffix).name
        persist = Path(f"/mnt/uui-drive-{devname}")
        if persist.is_mount():
            return persist
    # 3. Try udisksctl - lets the desktop automounter own the mount path
    if shutil.which("udisksctl"):
        for part in (str(p) + "1", str(p) + "p1", str(p)):
            if not Path(part).exists():
                continue
            try:
                r = _run(
                    ["udisksctl", "mount", "--block-device", part,
                     "--no-user-interaction"],
                    capture_output=True, text=True, timeout=8,
                )
                if r.returncode == 0:
                    m = re.search(r"at (.+?)\.?$", r.stdout.strip())
                    if m:
                        mp = Path(m.group(1).rstrip("."))
                        if mp.is_dir():
                            return mp
            except Exception:
                ignored()
    # 4. Manual mount fallback into a named temp dir
    for part in (str(p) + "1", str(p) + "p1"):
        part_path = Path(part)
        if not part_path.exists():
            continue
        tmp_mnt = f"/mnt/uui-{'ro' if readonly else 'rw'}-{part_path.name}"
        try:
            os.makedirs(tmp_mnt, exist_ok=True)
            opts = "ro" if readonly else "rw"
            r = _run(["mount", "-o", opts, part, tmp_mnt],
                     capture_output=True, timeout=5)
            if r.returncode == 0:
                _temp_mounts[tmp_mnt] = part
                return Path(tmp_mnt)
            try:
                os.rmdir(tmp_mnt)
            except OSError:
                ignored()
        except Exception:
            ignored()
    return None


def drive_root_cleanup(drive: Path):
    key = str(drive)
    if key in _temp_mounts:
        try:
            _run(["umount", key], capture_output=True, timeout=5)
        except Exception:
            ignored()
        try:
            os.rmdir(key)
        except OSError:
            ignored()
        _temp_mounts.pop(key, None)


# ── installed_ventoy_version() ──────────────────────────────────────────
# Ventoy writes its own version to grub/grub.cfg on VTOYEFI - the hidden
# ~32MB FAT partition it creates alongside the real data partition - as
# a line reading `set VENTOY_VERSION="X.Y.Z"`. Nothing about that lives
# on the visible data partition, so telling the user "your drive is
# still running an older Ventoy" needs a dedicated read of that one
# file off the EFI partition specifically. Best-effort throughout:
# returns None (not an exception) if the partition can't be found,
# mounted, or read, since this is a diagnostic display value, not
# something install/prepare/etc. depend on.

_VENTOY_VERSION_RE = re.compile(r'set\s+VENTOY_VERSION\s*=\s*"([^"]+)"', re.IGNORECASE)


def _parse_ventoy_version_from_grub_cfg(text: str) -> Optional[str]:
    m = _VENTOY_VERSION_RE.search(text)
    return m.group(1) if m else None


def _read_grub_cfg_version(mount_root: Path) -> Optional[str]:
    cfg = mount_root / "grub" / "grub.cfg"
    try:
        if cfg.is_file():
            return _parse_ventoy_version_from_grub_cfg(cfg.read_text(errors="replace"))
    except OSError:
        ignored()
    return None


def _installed_ventoy_version_linux(d: dict) -> Optional[str]:
    """Reads the installed Ventoy version from VTOYEFI's grub.cfg.

    Path order was previously: (1) trust whatever's already mounted via
    /proc/mounts, only falling back to (2) our own brief self-managed
    mount if nothing was already mounted. That was backwards for this
    call's actual use - right after an Update job, when this is exactly
    the version being re-checked. Ventoy's own update mode rewrites the
    ENTIRE VTOYEFI partition (grub.cfg included) via a raw `dd` straight
    to the block device (confirmed against Ventoy's own VentoyWorker.sh source),
    bypassing the filesystem layer - if partition 2 was already mounted
    by a desktop automounter (GVFS/udisks2 on GNOME/KDE, common for a
    plugged-in USB drive) before or during that raw write, that mount's
    cached view has no reason to reflect the new on-disk content. That's
    the direct cause of "Update runs successfully, but re-checking right
    afterward still reports the old version."

    Now tries our OWN fresh, self-managed mount FIRST - a brand-new
    mount() we establish ourselves after the write has already completed
    (see prepare.py's _run_prepare_linux, which unmounts verified-clean
    before writing and syncs afterward) is guaranteed to see current
    on-disk state, not a cache we don't control the history of. Falling
    back to an already-mounted view only if establishing our own mount
    fails (e.g. genuinely busy) - better than nothing, but a second
    choice now rather than the first."""
    device = d.get("device") or ""
    if not device:
        return None
    candidates = [f"{device}2", f"{device}p2"]

    # 1. Our own brief, self-managed mount - freshest possible read.
    for cand in candidates:
        if not Path(cand).exists():
            continue
        tmp_mnt = f"/mnt/uui-vtoyefi-{Path(cand).name}"
        mounted_here = False
        try:
            os.makedirs(tmp_mnt, exist_ok=True)
            r = _run(["mount", "-o", "ro", cand, tmp_mnt],
                     capture_output=True, timeout=5)
            if r.returncode != 0:
                try:
                    os.rmdir(tmp_mnt)
                except OSError:
                    ignored()
                continue
            mounted_here = True
            v = _read_grub_cfg_version(Path(tmp_mnt))
            if v:
                return v
        except Exception:
            ignored()
        finally:
            if mounted_here:
                try:
                    _run(["umount", tmp_mnt], capture_output=True, timeout=5)
                except Exception:
                    ignored()
                try:
                    os.rmdir(tmp_mnt)
                except OSError:
                    ignored()

    # 2. Fall back to whatever's already mounted (e.g. the desktop
    #    automounted it) only if we couldn't get our own mount - a
    #    possibly-stale view is better than no answer at all here.
    for cand in candidates:
        mnt = _mountpoint_for_device(cand)
        if mnt:
            v = _read_grub_cfg_version(Path(mnt))
            if v:
                return v
    return None


def _installed_ventoy_version_windows(d: dict) -> Optional[str]:
    # 1. Cheap path first: VTOYEFI already has a drive letter (Windows
    #    does sometimes auto-assign one, like any other volume) and
    #    _dedupe_by_disk() already grouped it into this entry's
    #    "letters" list alongside the real data-partition letter - see
    #    _drive_path_str()'s docstring in uui_py.py for that grouping.
    primary = (d.get("device") or "").rstrip("\\")
    for letter in (d.get("letters") or [primary]):
        letter = (letter or "").rstrip("\\")
        if not letter or letter == primary:
            continue
        v = _read_grub_cfg_version(Path(letter + "\\"))
        if v:
            return v

    # 2. Not lettered - read it via its \\?\Volume{GUID}\ path instead
    #    of assigning it a drive letter. A mounted volume is reachable
    #    by that path regardless of whether it has a letter, so this
    #    reads the file without ever giving VTOYEFI a letter in the
    #    first place - no new "drive" flashing into This PC/Explorer
    #    for the user to notice, and nothing to clean up afterward.
    disk_num = d.get("disk_num")
    if not disk_num:
        return None
    try:
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Get-Partition -DiskNumber {int(disk_num)} | "
             "Where-Object { $_.Size -lt 1GB } | Get-Volume | "
             "Select-Object Path | ConvertTo-Json -Compress"],
            text=True, errors="replace", timeout=15,
        ).strip()
    except Exception:
        return None
    if not out:
        return None
    try:
        payload = json.loads(out)
    except ValueError:
        return None
    if isinstance(payload, dict):
        payload = [payload]

    for vol in payload:
        vpath = vol.get("Path")
        if not vpath:
            continue
        v = _read_grub_cfg_version(Path(vpath))
        if v:
            return v
    return None


def installed_ventoy_version(d: dict) -> Optional[str]:
    """Best-effort read of the Ventoy version actually on this drive
    (from VTOYEFI's grub/grub.cfg), for comparison against this build's
    packaged_ventoy_version() (see prepare.py). None means unknown/not
    determinable - e.g. the drive isn't Ventoy-prepared yet, or the EFI
    partition couldn't be read - not necessarily "out of date"."""
    try:
        return _installed_ventoy_version_windows(d) if IS_WINDOWS \
            else _installed_ventoy_version_linux(d)
    except Exception:
        return None


# Preflight "can the current user actually write here?" check. On
# Windows this is just a permission-error message (no chown/remount
# concept applies); on Linux it can chown and/or remount with uid=/gid=
# for filesystems with no real per-file ownership (vfat/exFAT/ntfs).

def _linux_mount_info(drive: Path) -> Optional[Tuple[str, str, str]]:
    """Return (device, fstype, options) for drive's filesystem from
    /proc/mounts, or None if it can't be determined."""
    if IS_WINDOWS:
        return None
    try:
        drive_s = str(drive)
        best_mp, best = "", None
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 4:
                    continue
                dev = parts[0]
                mp = parts[1].replace("\\040", " ")
                fstype = parts[2]
                opts = parts[3]
                if drive_s == mp or drive_s.startswith(mp.rstrip("/") + "/"):
                    if len(mp) > len(best_mp):
                        best_mp, best = mp, (dev, fstype, opts)
        return best
    except OSError:
        return None


_NO_OWNER_FILESYSTEMS = ("vfat", "exfat", "ntfs", "ntfs3", "fuseblk")

_drive_writable_locks: Dict[str, threading.Lock] = {}
_drive_writable_locks_guard = threading.Lock()


def _get_drive_writable_lock(drive: Path) -> threading.Lock:
    key = str(drive)
    with _drive_writable_locks_guard:
        lock = _drive_writable_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _drive_writable_locks[key] = lock
        return lock


def _ensure_drive_writable(target_dir: Path, drive: Path, q,
                            ask_password_callback: Optional[Callable[[], Optional[str]]] = None) -> bool:
    """Returns True if target_dir is (now) writable. Returns False if
    elevation was needed and failed/declined — callers should log a
    done/error message themselves and stop."""
    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    needs_elevation = False
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        needs_elevation = True

    if not needs_elevation and not os.access(target_dir, os.W_OK):
        needs_elevation = True

    if not needs_elevation:
        return True

    if IS_WINDOWS:
        log(f"Permission denied writing to {target_dir}. "
            "Try running UUI-Python as Administrator.", "error")
        return False

    lock = _get_drive_writable_lock(drive)
    with lock:
        if os.access(target_dir, os.W_OK):
            return True

        log("Permission denied - retrying with elevated privileges "
            "(you may be prompted for your password) ...")

        uid, gid = os.getuid(), os.getgid()
        root = uui_root(drive)
        dir_q = json.dumps(str(target_dir))
        root_q = json.dumps(str(root))
        drive_q = json.dumps(str(drive))

        script = (
            f"mkdir -p {dir_q}\n"
            f"chown -R {uid}:{gid} {root_q} 2>/dev/null || true\n"
            f"mount -o remount,rw {drive_q} 2>/dev/null || true\n"
        )
        rc = sudo_script(script, q, ask_password_callback=ask_password_callback)
        if rc != 0:
            log(f"Could not gain write access to {target_dir}.", "error")
            return False

        if os.access(target_dir, os.W_OK):
            return True

        info = _linux_mount_info(drive)
        if info and info[1] in _NO_OWNER_FILESYSTEMS:
            device, fstype, opts = info
            kept = [o for o in opts.split(",")
                    if o and not o.startswith(("uid=", "gid=", "ro"))]
            kept += [f"uid={uid}", f"gid={gid}", "rw"]
            new_opts = ",".join(kept)
            log(f"{drive} is {fstype}-formatted and wasn't mounted with a "
                f"uid= option (defaults to root-owned) - remounting with "
                f"uid={uid},gid={gid} ...", "warn")

            dev_q = json.dumps(device)
            fst_q = json.dumps(fstype)
            opts_q = json.dumps(new_opts)
            remount_script = (
                f"if ! umount {drive_q} 2>&1; then\n"
                f"  echo 'umount failed - checking what still has it open:'\n"
                f"  fuser -vm {drive_q} 2>&1 || true\n"
                f"  echo 'retrying with a lazy unmount...'\n"
                f"  umount -l {drive_q}\n"
                f"fi\n"
                f"mount -t {fst_q} -o {opts_q} {dev_q} {drive_q}\n"
            )
            rc2 = sudo_script(remount_script, q, ask_password_callback=ask_password_callback)
            if rc2 != 0:
                log(f"Could not remount {drive} with the needed options - it "
                    "may be busy (something has a file open on it, or a "
                    "terminal is cd'd into it). Close anything using the "
                    f"drive and try again, or run manually:\n"
                    f"  sudo umount {drive} && sudo mount -t {fstype} "
                    f"-o {new_opts} {device} {drive}", "error")
                return False

        if not os.access(target_dir, os.W_OK):
            still_ro = bool(_linux_mount_info(drive) and
                             "ro" in _linux_mount_info(drive)[2].split(","))
            if still_ro:
                log(f"{drive} is still mounted read-only after trying to fix "
                    "that. This usually means the device itself is hardware "
                    "write-protected, rather than a permissions problem. "
                    "Check for a physical write-protect switch.", "error")
            else:
                log(f"Still no write access to {target_dir} after elevation. "
                    "As a workaround, you can run UUI-Python itself with "
                    "sudo for this session.", "error")
            return False
        return True


_UNMOUNTABLE_FSTYPES = {"swap", "crypto_luks", "lvm2_member", "linux_raid_member"}


_PSEUDO_DISK_PREFIXES = ("zram", "ram", "nbd")


def _is_pseudo_disk(name: str) -> bool:
    """True for kernel pseudo block devices that are never a real drive:
    zram (compressed RAM swap), ram (brd RAM disks) and nbd (network block
    devices). lsblk reports them as TYPE "disk" with no transport, so they
    would otherwise slip through the "all drives" filter as a virtual disk."""
    n = (name or "").strip()
    return any(n.startswith(p) and n[len(p):].isdigit() for p in _PSEUDO_DISK_PREFIXES)


def _lsblk_size_to_gb(size_str: str) -> float:
    s = (size_str or "").strip().upper()
    if not s:
        return 0.0
    mult = {"K": 1 / 1024**2, "M": 1 / 1024, "G": 1, "T": 1024, "P": 1024**2}
    unit = s[-1]
    try:
        if unit in mult:
            return round(float(s[:-1]) * mult[unit], 1)
        return round(float(s) / 1024**3, 1)
    except ValueError:
        return 0.0


_failed_automount: set = set()


def _try_automount(part_dev_path: str, part_name: str) -> str:
    """Best-effort mount of an unmounted partition, so a freshly-plugged
    drive shows up even without a desktop automounter session (headless
    boxes, minimal WMs, or launched via pkexec/sudo). Returns the
    mountpoint on success, "" on failure."""
    if shutil.which("udisksctl"):
        try:
            r = _run(
                ["udisksctl", "mount", "--block-device", part_dev_path,
                 "--no-user-interaction"],
                capture_output=True, text=True, timeout=3,
            )
            if r.returncode == 0:
                m = re.search(r"at (.+?)\.?$", r.stdout.strip())
                if m:
                    mp = m.group(1).rstrip(".")
                    if os.path.isdir(mp):
                        return mp
        except Exception:
            ignored()
    tmp_mnt = f"/mnt/uui-drive-{part_name}"
    try:
        os.makedirs(tmp_mnt, exist_ok=True)
        r = _run(["mount", part_dev_path, tmp_mnt],
                  capture_output=True, timeout=3)
        if r.returncode == 0:
            return tmp_mnt
        try:
            os.rmdir(tmp_mnt)
        except OSError:
            ignored()
    except Exception:
        ignored()
    return ""


_WINDOWS_PROBE_FSTYPES = ("ntfs", "ntfs3", "ntfs-3g", "fuseblk")
_windows_probe_cache: Dict[Tuple[str, str, str], bool] = {}


def _probe_partition(part_path: str, part_name: str, mnt: str, check) -> Optional[bool]:
    """check(root) on this partition's files: uses its existing mount if it has
    one, otherwise mounts it read-only just long enough to look (root: mount;
    otherwise udisksctl, never asking for a password). None = couldn't tell."""
    if mnt:
        return check(Path(mnt))
    if os.geteuid() == 0:
        tmp_mnt = f"/mnt/uui-winprobe-{part_name}"
        mounted = False
        try:
            os.makedirs(tmp_mnt, exist_ok=True)
            r = _run(["mount", "-o", "ro,noexec,nosuid,nodev", part_path, tmp_mnt],
                     capture_output=True, timeout=8)
            if r.returncode != 0:
                return None
            mounted = True
            return check(Path(tmp_mnt))
        except Exception:
            return None
        finally:
            if mounted:
                try:
                    _run(["umount", tmp_mnt], capture_output=True, timeout=8)
                except Exception:
                    ignored()
            try:
                os.rmdir(tmp_mnt)
            except OSError:
                ignored()
    if shutil.which("udisksctl"):
        mounted = False
        try:
            r = _run(["udisksctl", "mount", "--block-device", part_path,
                      "--options", "ro,noexec,nosuid,nodev", "--no-user-interaction"],
                     capture_output=True, text=True, timeout=8)
            if r.returncode != 0:
                return None
            mounted = True
            m = re.search(r"at (.+?)\.?$", r.stdout.strip())
            if not m or not os.path.isdir(m.group(1).rstrip(".")):
                return None
            return check(Path(m.group(1).rstrip(".")))
        except Exception:
            return None
        finally:
            if mounted:
                try:
                    _run(["udisksctl", "unmount", "--block-device", part_path,
                          "--no-user-interaction"], capture_output=True, timeout=8)
                except Exception:
                    ignored()
    return None


def _probe_partition_for_windows(part_path: str, part_name: str, mnt: str) -> Optional[bool]:
    """Does this NTFS partition hold a Windows system? None = couldn't tell."""
    return _probe_partition(part_path, part_name, mnt, has_windows_system)

def _linux_disk_has_windows(dev: dict, removable: bool) -> bool:
    """True if any NTFS partition of this lsblk disk entry holds a Windows
    system, in which case the whole disk is hidden. An NTFS partition that
    can't be inspected also hides the disk when it is a fixed (non-removable)
    one; an uninspectable removable stick stays listed, since NTFS data
    sticks are common and ordinary."""
    unverified = False
    for p in dev.get("children") or []:
        if (p.get("fstype") or "").strip().lower() not in _WINDOWS_PROBE_FSTYPES:
            continue
        part_path = f"/dev/{p['name']}"
        key = (part_path, (p.get("uuid") or ""), (p.get("size") or ""))
        res = _windows_probe_cache.get(key)
        if res is None:
            mnt = (p.get("mountpoint") or "").strip() or _mountpoint_for_device(part_path)
            res = _probe_partition_for_windows(part_path, p["name"], mnt)
            if res is not None:
                _windows_probe_cache[key] = res
        if res:
            return True
        if res is None:
            unverified = True
    return unverified and not removable


def _linux_disk_allows_erase(dev: dict) -> bool:
    """An ALLOWERASE file in the top folder of a mounted partition of this lsblk
    disk entry lists it even though it holds an installed system. Never for a disk
    the running system is on."""
    if _linux_disk_is_running(dev):
        return False
    try:
        if protect.device_is_boot_backing(f"/dev/{dev.get('name', '')}"):
            return False
    except Exception:
        return False
    for p in dev.get("children") or []:
        mnt = (p.get("mountpoint") or "").strip() or _mountpoint_for_device(f"/dev/{p['name']}")
        if mnt and has_allow_erase_marker(mnt):
            return True
    return False


# ── Linux: disks left out of the drive list ─────────────────────────────────
# A drive list for making USB boot drives has no business offering a computer's
# own disks, and working out "the disk we booted from" can go wrong (a second
# Linux on another disk, a stale root= on the kernel command line). So, on
# Linux, a disk is left out when
#   * the running system is on it - something on it is mounted at /, /boot,
#     /boot/efi, /home, /usr, /var or as swap, or it is the boot disk found by
#     protect.boot_backing_disks; or
#   * it holds an installed operating system: Windows (see _linux_disk_has_windows),
#     Linux (an os-release file on one of its partitions, or a swap partition) or
#     macOS (an APFS / HFS+ partition). On a fixed disk, a Linux file system,
#     LVM or LUKS partition that can't be looked into counts too.
# An ALLOWERASE file in the top folder of any of its volumes lists an OS disk
# again; never one the running system is on. YUMI / UUI (Ventoy) drives are
# always listed - including the one PendriveLinux OS was booted from, which then
# shows as protected: ISOs can be added to it, it can't be erased.
_RUNNING_MOUNTS = ("/", "/boot", "/boot/efi", "/efi", "/home", "/usr", "/var", "[SWAP]")
_LINUX_PROBE_FSTYPES = ("ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "jfs", "reiserfs")
_MACOS_FSTYPES = ("apfs", "hfsplus", "hfs")
_linux_probe_cache: dict = {}


def has_linux_system(root) -> bool:
    """True if the folder `root` (a mounted partition) is an installed Linux
    system's root: it has etc/os-release or usr/lib/os-release (also inside a
    btrfs '@' root subvolume)."""
    base = Path(str(root))
    for rel in ("etc/os-release", "usr/lib/os-release",
                "@/etc/os-release", "@/usr/lib/os-release", "@rootfs/etc/os-release"):
        try:
            if (base / rel).exists():
                return True
        except OSError:
            ignored()
    return False


def _is_ventoy_layout(dev: dict) -> bool:
    """A Ventoy disk - a YUMI / UUI drive: it has Ventoy's VTOYEFI partition."""
    return any((p.get("label") or "").strip().upper() == "VTOYEFI"
               for p in dev.get("children") or [])


def _linux_disk_is_running(dev: dict) -> bool:
    """The running system is on this lsblk disk entry."""
    for p in dev.get("children") or []:
        if (p.get("mountpoint") or "").strip() in _RUNNING_MOUNTS:
            return True
    try:
        return protect.device_is_boot_backing(f"/dev/{dev.get('name', '')}")
    except Exception:
        return False


def _linux_disk_os(dev: dict, removable: bool) -> str:
    """'Windows', 'Linux', 'macOS' or '' - the installed system on this lsblk disk
    entry, as far as can be told without asking for a password."""
    if _linux_disk_has_windows(dev, removable):
        return "Windows"
    unverified = False
    for p in dev.get("children") or []:
        fs = (p.get("fstype") or "").strip().lower()
        if fs in _MACOS_FSTYPES:
            return "macOS"
        if fs == "swap":
            return "Linux"
        if fs in ("lvm2_member", "crypto_luks"):
            unverified = True             # can't look inside without unlocking it
            continue
        if fs not in _LINUX_PROBE_FSTYPES:
            continue
        part_path = f"/dev/{p['name']}"
        key = (part_path, (p.get("uuid") or ""), (p.get("size") or ""))
        res = _linux_probe_cache.get(key)
        if res is None:
            mnt = (p.get("mountpoint") or "").strip() or _mountpoint_for_device(part_path)
            res = _probe_partition(part_path, p["name"], mnt, has_linux_system)
            if res is not None:
                _linux_probe_cache[key] = res
        if res:
            return "Linux"
        if res is None:
            unverified = True
    return "Linux" if (unverified and not removable) else ""


def _linux_disk_hidden(dev: dict, removable: bool) -> str:
    """Why this lsblk disk entry is left out of the list ('running', 'Windows',
    'Linux', 'macOS'), or '' to list it."""
    ventoy = _is_ventoy_layout(dev)
    if _linux_disk_is_running(dev):
        return "" if ventoy else "running"
    if ventoy:
        return ""
    os_name = _linux_disk_os(dev, removable)
    if os_name and not _linux_disk_allows_erase(dev):
        return os_name
    return ""


def list_drives(all_drives: bool = False) -> List[dict]:
    """Cross-platform drive enumeration - lists removable drives (or all
    drives, if all_drives=True), including size, filesystem, prepared/
    UUI status, and free space for each."""
    drives: List[dict] = []
    if IS_WINDOWS:
        for fn in (_list_drives_windows_ps,
                   _list_drives_windows_wmic,
                   _list_drives_windows_letters):
            try:
                drives = fn(all_drives)
            except Exception:
                drives = []
            if drives:
                break
        global _LAST_WIN_RESULT
        win_disks: Set[str] = set()
        win_unsure = False
        if drives:
            try:
                win_letters, win_disks, win_unsure = _windows_systems_among(drives)
                _LAST_WIN_RESULT = (set(win_letters), set(win_disks))
            except Exception:
                # Never fail open: reuse the last answer, and keep raw disks out.
                win_letters, win_disks = (set(x) for x in _LAST_WIN_RESULT)
                win_unsure = True
            drives = [
                d for d in drives
                if (d.get("device") or "").rstrip("\\").upper() not in win_letters
                and not (d.get("disk_num") and d["disk_num"] in win_disks)
            ]
        virt_disks = _windows_virtual_disk_nums()
        if drives and (virt_disks or _BUSY_LETTERS):
            drives = [
                d for d in drives
                if (d.get("device") or "").rstrip("\\").upper() not in _BUSY_LETTERS
                and not (d.get("disk_num") and d["disk_num"] in virt_disks)
            ]
        drives = _dedupe_by_disk(drives) if drives else []
        try:
            covered = {d.get("disk_num") for d in drives if d.get("disk_num")}
            covered |= _windows_protected_disk_nums()
            covered |= win_disks      # hidden Windows disks must not reappear as raw disks
            covered |= virt_disks     # nor attached VHDs
            if not win_unsure:        # a Windows disk we couldn't place could come back raw
                drives += _list_windows_raw_disks(all_drives, covered)
        except Exception:
            ignored()
        if not drives:
            return [{"error": "No drives found - enter path manually"}]
    else:
        try:
            out = _check_output(
                ["lsblk", "-J", "-o",
                 "NAME,SIZE,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINT,RM,TRAN,MODEL"],
                text=True, timeout=5,
            )
            data = json.loads(out)
            script_dev, script_mnt = _script_device_and_mount()

            for dev in data.get("blockdevices", []):
                if dev.get("type") != "disk":
                    continue
                if _is_pseudo_disk(dev.get("name", "")):
                    continue
                rm = str(dev.get("rm", "0")).strip() in ("1", "true")
                tran = (dev.get("tran") or "").strip().lower()
                model = (dev.get("model") or "").strip()

                is_usb = rm or tran in ("usb", "mmc")
                # With all_drives (what the app always asks for) every disk is
                # listed - internal SATA and NVMe too. Only real USB / SD drives
                # count as removable: an internal disk shown as removable would
                # skip the "might not be the drive you want" caution and the
                # typed-ERASE step. (VirtualBox passes USB sticks through as
                # SATA, so in a VM they are treated as internal - one extra step.)
                if not (is_usb or all_drives):
                    continue

                # Leave out the disk the running system is on and disks holding an
                # installed Windows / Linux / macOS (unless ALLOWERASE) - see
                # _linux_disk_hidden. YUMI / UUI drives are always listed.
                if _linux_disk_hidden(dev, is_usb):
                    continue

                parts = dev.get("children", [])
                if parts:
                    best_part = None
                    best_mnt = ""
                    for p in parts:
                        mnt = (p.get("mountpoint") or "").strip()
                        lbl = (p.get("label") or "").strip().upper()
                        if lbl in ("VTOYEFI", "EFI", "ESP", protect.OS_ROOT_LABEL):
                            continue
                        if mnt == "/":
                            continue
                        if best_part is None:
                            best_part = p
                            best_mnt = mnt
                        elif mnt and not best_mnt:
                            best_part = p
                            best_mnt = mnt
                    if best_part is None and parts:
                        for p in parts:
                            mnt = (p.get("mountpoint") or "").strip()
                            if not mnt or mnt != "/":
                                best_part = p
                                best_mnt = mnt
                                break
                    if best_part is not None:
                        p = best_part
                        mnt = best_mnt
                        fstype = (p.get("fstype") or "").strip()
                        label = (p.get("label") or dev.get("label") or "").strip()
                        display = label or dev["name"].upper()
                        if model:
                            display = f"{display} ({model})"

                        if not mnt:
                            mnt = _mountpoint_for_device(f"/dev/{p['name']}")
                        if not mnt:
                            persist = f"/mnt/uui-drive-{p['name']}"
                            if os.path.ismount(persist):
                                mnt = persist

                        part_dev_path = f"/dev/{p['name']}"

                        if (not mnt and fstype
                                and fstype.lower() not in _UNMOUNTABLE_FSTYPES
                                and part_dev_path not in _failed_automount):
                            mnt = _try_automount(part_dev_path, p["name"])
                            if not mnt:
                                _failed_automount.add(part_dev_path)

                        if not mnt and not fstype:
                            running_from = bool(script_dev and part_dev_path == script_dev)
                            if running_from:
                                continue
                            drives.append({
                                "path": "",
                                "label": display,
                                "fs": "RAW",
                                "total_gb": _lsblk_size_to_gb(p.get("size", "")),
                                "used_gb": 0,
                                "device": f"/dev/{dev['name']}",
                                "partition": part_dev_path,
                                "mounted": False,
                                "unformatted": True,
                                "size": dev.get("size", "?"),
                                "model": model,
                                "removable": is_usb,
                                "prepared": False, "can_update": False,
                                "has_ventoy": False, "has_uui": False, "org_root": None,
                            })
                            continue

                        if not mnt:
                            continue

                        running_from = False
                        if script_dev and part_dev_path == script_dev:
                            running_from = True
                        elif mnt and str(BASE_DIR).startswith(mnt.rstrip("/") + "/"):
                            running_from = True
                        # The drive we're running from is listed but marked
                        # protected (see protect.py) so nothing can erase it.
                        used_gb, total_gb = _disk_usage(mnt)
                        drives.append({
                            **({"protected": "running"} if running_from else {}),
                            "path": mnt,
                            "label": display,
                            "fs": fstype,
                            "total_gb": total_gb,
                            "used_gb": used_gb,
                            "device": f"/dev/{dev['name']}",
                            "partition": part_dev_path,
                            "mounted": True,
                            **_safe_drive_status(Path(mnt)),
                            "size": dev.get("size", "?"),
                            "model": model,
                            "removable": is_usb,
                        })
                else:
                    display = (dev.get("label") or dev["name"].upper())
                    if model:
                        display = f"{display} ({model})"
                    fstype = (dev.get("fstype") or "").strip()
                    drives.append({
                        "path": "",
                        "label": display,
                        "fs": fstype or "RAW",
                        "total_gb": _lsblk_size_to_gb(dev.get("size", "")),
                        "used_gb": 0,
                        "device": f"/dev/{dev['name']}",
                        "partition": "",
                        "mounted": False,
                        "unformatted": not fstype,
                        "size": dev.get("size", "?"),
                        "model": model,
                        "removable": is_usb,
                        "prepared": False, "can_update": False,
                        "has_ventoy": False, "has_uui": False, "org_root": None,
                    })
        except Exception as e:
            drives.append({"error": f"{type(e).__name__}: {e}"})
    try:
        protect.annotate(drives)
    except Exception:
        ignored()
    # Scan-time identity of each whole disk (size/model/serial/WWN/PTUUID/bus):
    # whatever the user selects carries the identity they were shown, and the
    # Prepare/Wipe/OS-image workers re-check it (see guard.py).
    try:
        from . import guard
        guard.annotate_fingerprints_linux(drives)
        guard.annotate_fingerprints_windows(drives)
    except Exception:
        ignored()
    try:
        roots = set()
        for d in drives:
            p = d.get("path")
            if p:
                roots.add(str(Path(p)))
                roots.add(str(p))
        prune_ventoy_memory(roots)
    except Exception:
        ignored()
    return drives


# ── Ventoy2Disk locator (Windows) ───────────────────────────────────────

def find_ventoy2disk(tmp_dir: Path) -> Optional[Path]:
    """Locate Ventoy2Disk.exe inside an extracted Ventoy zip — prefer
    top-level (not altexe/)."""
    for vdir in sorted(tmp_dir.glob("ventoy-*")):
        for name in ("Ventoy2Disk.exe", "Ventoy2Disk_X64.exe"):
            candidate = vdir / name
            if candidate.is_file():
                return candidate
    for name in ("Ventoy2Disk.exe", "Ventoy2Disk_X64.exe"):
        for candidate in tmp_dir.rglob(name):
            if "altexe" not in candidate.parts:
                return candidate
    for name in ("Ventoy2Disk.exe", "Ventoy2Disk_X64.exe"):
        for candidate in tmp_dir.rglob(name):
            return candidate
    return None


# Needs a Tk password-prompt dialog on the calling (main) thread - taken
# as a callback the caller supplies, rather than this module importing
# any Tk dependency directly, since this module is meant to be UI-
# framework-agnostic (the drive-listing functions above have no Tk
# dependency at all). The GUI layer wires an actual password-dialog
# implementation in ask_password_callback.

def sudo_script(script: str, q, ask_password_callback: Optional[Callable[[], Optional[str]]] = None,
                 line_callback: Optional[Callable[[str], None]] = None) -> int:
    """Write script to a temp file and run it with sudo/pkexec, streaming
    lines to q (a queue.Queue, or anything with .put()).

    Elevation strategy (Linux, non-root):
      1. Already root                 -> run directly.
      2. sudo with cached credentials -> sudo -E (passwordless, silent).
      3. pkexec available             -> pkexec shows a native GUI auth dialog.
      4. sudo available, no cache     -> ask_password_callback() for a
                                         password, feed it to sudo via stdin.
      5. Nothing works                -> error message with manual fallback hint.
    """
    def emit(line: str):
        if line_callback is not None:
            line_callback(line)
        else:
            q.put({"type": "log", "text": line})

    if IS_WINDOWS:
        q.put({"type": "error", "text": "sudo_script() is not supported on Windows."})
        return 1

    fd, tmp = tempfile.mkstemp(suffix=".sh", prefix="uui-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("#!/usr/bin/env bash\n")
            f.write(script)
        os.chmod(tmp, 0o700)

        if os.geteuid() == 0:
            cmd = ["bash", tmp]
            proc = _popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, bufsize=1)
            for line in proc.stdout:
                emit(line.rstrip())
            proc.wait()
            return proc.returncode

        has_sudo = bool(shutil.which("sudo"))
        has_pkexec = bool(shutil.which("pkexec"))

        if has_sudo:
            test = _run(["sudo", "-n", "true"], capture_output=True, timeout=3)
            if test.returncode == 0:
                cmd = ["sudo", "-E", "bash", tmp]
                proc = _popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, bufsize=1)
                for line in proc.stdout:
                    emit(line.rstrip())
                proc.wait()
                return proc.returncode

        if has_pkexec:
            cmd = ["pkexec", "bash", tmp]
            proc = _popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, bufsize=1)
            for line in proc.stdout:
                emit(line.rstrip())
            proc.wait()
            return proc.returncode

        if has_sudo:
            password = ask_password_callback() if ask_password_callback else None
            if password is None:
                q.put({"type": "error", "text": "Password prompt cancelled."})
                return 1
            proc = _popen(
                ["sudo", "-SE", "bash", tmp],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
            try:
                proc.stdin.write(password + "\n")
                proc.stdin.close()
            except BrokenPipeError:
                pass
            for line in proc.stdout:
                stripped = line.rstrip()
                if stripped.lower().startswith("[sudo]"):
                    continue
                emit(stripped)
            proc.wait()
            if proc.returncode == 1:
                q.put({"type": "error", "text": "Incorrect password - operation cancelled."})
            return proc.returncode

        q.put({"type": "error",
               "text": "No sudo or pkexec found. Run: sudo ./uui_py"})
        return 1
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            ignored()


def eject_drive(drive_path: str) -> Tuple[bool, str]:
    """Best-effort "safely remove" of the USB drive that holds `drive_path`.
    Returns (ok, message). Never raises."""
    import shutil
    try:
        root = drive_root(drive_path)
        if not root:
            return False, "The drive is no longer available."
        if IS_WINDOWS:
            letter = str(root)[:2]
            # Like "Safely Remove Hardware": eject the USB device itself, which
            # also works for drives Windows shows as "Local Disk" and says why
            # when something blocks it. Explorer's Eject verb is the fallback
            # when that doesn't apply.
            from . import winnative
            from .wineject import eject_letter, leave_drive
            leave_drive(letter)
            disk = winnative.letter_disk_num(letter)
            if disk:
                res = eject_letter(letter, disk, _run)
                if res is not None:
                    return res
            ps = ("$s = New-Object -ComObject Shell.Application; "
                  f"$s.Namespace(17).ParseName('{letter}').InvokeVerb('Eject')")
            _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                 capture_output=True, text=True, timeout=30)
            for _ in range(20):
                if not os.path.exists(letter + "\\"):
                    return True, f"{letter} was ejected - it is safe to unplug the drive."
                time.sleep(0.5)
            return False, (f"Windows didn't eject {letter} (a file on it may still be open). "
                           "Close any windows or programs using the drive and try again.")
        try:
            os.sync()
        except Exception:
            ignored()
        src = _run(["findmnt", "-no", "SOURCE", "--target", str(root)],
                   capture_output=True, text=True, timeout=10).stdout.strip()
        if not src.startswith("/dev/"):
            return False, "Could not work out which device this drive is."
        disk = _run(["lsblk", "-no", "PKNAME", src], capture_output=True, text=True,
                    timeout=10).stdout.split()
        disk = "/dev/" + disk[0] if disk else src
        if not shutil.which("udisksctl"):
            return False, ("udisksctl is not installed, so the drive can't be ejected from here. "
                           "The files were flushed; unmount the drive from your file manager "
                           "before unplugging it.")
        parts = _run(["lsblk", "-nro", "NAME,MOUNTPOINT", disk], capture_output=True,
                     text=True, timeout=10).stdout.splitlines()
        for line in parts:
            bits = line.split(None, 1)
            if len(bits) == 2 and bits[1].strip():
                _run(["udisksctl", "unmount", "-b", "/dev/" + bits[0]],
                     capture_output=True, text=True, timeout=30)
        r = _run(["udisksctl", "power-off", "-b", disk], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "power-off failed").strip()
        return True, "The drive was ejected - it is safe to unplug it."
    except Exception as exc:
        return False, f"Eject failed: {exc}"
