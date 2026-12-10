"""
uui_engine/wintogo.py — Windows-To-Go (bootable VHDX) install support.

Corresponds to UUI.nsi's InstallDistro.nsh "Run Windows on VHDx (Virtual
Hard Disk) from USB" branch. Windows-only — diskpart, DISM, and VHDX
mounting have no Linux equivalent, and this module makes no attempt to
fake one.

WHAT THIS DOES
  Rather than just copying a Windows ISO onto the drive for Ventoy to boot
  into Setup, this creates a VHDX (virtual hard disk) file, applies the
  ISO's install.wim/install.esd image directly into it (skipping Setup
  entirely - the same "Windows To Go" trick Microsoft's own now-retired
  feature used), and drops the finished VHDX onto the USB drive. Ventoy's
  own "VHD boot" plugin then lets Ventoy boot straight into that VHDX. The
  result is a full, already-installed-feeling Windows environment that
  boots from the USB, not a fresh installer.

STEP-BY-STEP:
  1. Build the VHDX in a LOCAL temp directory, not on the USB drive itself
     - applying a multi-GB WIM image is far faster against a local SSD
       than over a USB connection. Only the finished VHDX gets copied to
       the drive, at the very end.
  2. diskpart: create the expandable VHDX, attach it, partition, format,
     mark active - see _run_diskpart() / _create_and_attach_vhdx().
  3. Mount the source ISO directly via PowerShell Mount-DiskImage.
  4. Apply sources\\install.wim, .esd or a split install.swm into the mounted
     VHDX - prefers native Dism.exe, falls back to the bundled
     wimlib-imagex.exe if Dism.exe isn't present (some Windows editions
     omit it).
  5. Copy in an unattend.xml (AutoUnattend.xml bundled alongside this
     script) so first boot doesn't stop at Setup's OOBE prompts.
  6. diskpart: detach the VHDX so the file is no longer locked/mounted.
  7. Dismount the source ISO.
  8. Copy the finished VHDX onto the actual USB drive, then clean up the
     local temp copy.
  9. Ensure Ventoy's VHD-boot plugin is present on the drive (downloaded
     from the ventoy/vhdiso GitHub release), so Ventoy's boot menu
     actually offers to boot the VHDX.

GATING CONDITION: only two distro catalog entries route through this
pipeline ("Phoenix LiteOS", "Windows X-Lite", both from the
windowsxlite.com project), expressed through distros.json's
"cat": "Windows-On-VHD" field - see distros.is_windows_on_vhd(). There is
no user-facing toggle for this; which pipeline a distro selection routes
through (plain ISO copy vs. VHD apply) is entirely decided by that
category field.

DRIVE LETTER SELECTION: rather than hardcoding a fixed letter (a real,
if rare, possible collision on a machine with an unusual existing drive
letter assignment), diskpart assigns a letter itself and this module
discovers it after the fact by unique volume label
(_create_and_attach_vhdx() / _find_volume_letter_by_label()).

VHD SIZE: 30 GB is the floor (comfortably fits any current Windows
edition), adjustable upward from the GUI's size slider - the slider
starts at 30000 MB the moment "Windows To Go" is checked and can only be
dragged bigger, never smaller. run_install_windows_to_go() also
re-derives a real minimum from the chosen image's own reported size once
it's mounted (estimate_min_vhd_size_mb(), against the already-open ISO
mount) and raises the request further if that ever exceeds 30 GB;
otherwise the 30 GB floor from the GUI is used.

WIM IMAGE INDEX SELECTION: most Windows install.wim/install.esd files
contain several images (Home, Pro, Education, ...) as separate indices.
This module enumerates available images first (_get_image_indices()) and
calls ask_index_callback(images) when there's more than one - the GUI
layer wires that to a real selection dialog.
"""

from __future__ import annotations
from .errlog import ignored

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from uui_engine import drives
from uui_engine import guard

IS_WINDOWS = drives.IS_WINDOWS
BASE_DIR = drives.BASE_DIR
TOOLS_DIR = drives.TOOLS_DIR
WIN_ASSETS_DIR = BASE_DIR / "UUI4Windows"

USER_AGENT = "UUI-Python/1.0 (+https://pendrivelinux.com)"
VENTOY_VHDBOOT_URL = "https://github.com/ventoy/vhdiso/releases/latest/download/ventoy_vhdboot.zip"

_WNOW = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0


def _run(cmd, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("creationflags", _WNOW)
    return subprocess.run(cmd, **kw)


def _check_output(cmd, **kw) -> str:
    kw.setdefault("creationflags", _WNOW)
    return subprocess.check_output(cmd, **kw)


# ── Candidate check (cheap, GUI-side gate) ──────────────────────────────

# ── diskpart ─────────────────────────────────────────────────────────────

def _run_diskpart(script_text: str, q) -> int:
    fd, script_path = tempfile.mkstemp(suffix=".txt", prefix="uui-diskpart-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(script_text)
        proc = subprocess.Popen(
            ["diskpart", "/s", script_path],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            bufsize=1, creationflags=_WNOW,
        )
        for line in proc.stdout:
            stripped = line.rstrip()
            if stripped:
                q.put({"type": "log", "text": f"[diskpart] {stripped}"})
        proc.wait()
        return proc.returncode
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            ignored()


def _find_volume_letter_by_label(label: str, q, attempts: int = 10) -> Optional[str]:
    """Looks up the drive letter Windows actually assigned, by the unique
    volume label we just formatted it with - see module docstring for why
    this replaces pre-picking a letter ourselves."""
    script = f"(Get-Volume -FileSystemLabel '{label}' -ErrorAction SilentlyContinue).DriveLetter"
    for _ in range(attempts):
        try:
            out = _check_output(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                text=True, errors="replace", timeout=10,
            ).strip()
        except Exception:
            out = ""
        letter = out.splitlines()[-1].strip() if out else ""
        if letter and len(letter) == 1 and letter.isalpha():
            return letter.upper()
        time.sleep(0.5)
    return None


def _create_and_attach_vhdx(vhdx_path: Path, size_mb: int,
                             label: str, q) -> Optional[str]:
    """Creates+attaches the VHDX and lets Windows pick the drive letter
    itself (plain `assign`, no explicit letter) rather than pre-picking
    one - see module docstring's "drive letter selection" note for why:
    GetLogicalDrives() only reflects currently-MOUNTED volumes, but
    diskpart's letter assignment considers Windows' full reservation
    table (disconnected network drives, subst mappings, etc. can reserve
    a letter that was never visible to that check), so a letter that
    looked free could still be rejected by diskpart - which is exactly
    what happened in testing ("The specified drive letter is not free to
    be assigned"). Returns the assigned letter (e.g. "D") on success, or
    None on failure."""
    script = (
        f'create vdisk file="{vhdx_path}" type=expandable maximum={size_mb}\n'
        f'select vdisk file="{vhdx_path}"\n'
        f'attach vdisk\n'
        f'create par pri\n'
        f'assign\n'
        f'format fs=ntfs quick label="{label}"\n'
        f'active\n'
        f'exit\n'
    )
    q.put({"type": "log", "text": f"Creating a {size_mb} MB virtual hard disk ..."})
    rc = _run_diskpart(script, q)
    if rc != 0:
        return None
    q.put({"type": "log", "text": "Finding the drive letter Windows assigned it ..."})
    letter = _find_volume_letter_by_label(label, q)
    if not letter:
        q.put({"type": "error", "text": "The virtual disk was created, but couldn't "
                                         "determine which drive letter Windows assigned "
                                         "to it. Check Disk Management - if it's there, "
                                         "the VHDX at "
                                         f"{vhdx_path} can be applied to manually."})
        return None
    return letter


def _detach_vhdx(vhdx_path: Path, q) -> bool:
    script = (
        f'select vdisk file="{vhdx_path}"\n'
        f'detach vdisk\n'
        f'exit\n'
    )
    return _run_diskpart(script, q) == 0


# ── ISO mounting (native Windows, replaces the original's full 7-Zip
#    extraction of the whole ISO just to read one file out of it) ──────

def _mount_iso(iso_path: str) -> Optional[str]:
    script = (
        f"$img = Mount-DiskImage -ImagePath '{iso_path}' -PassThru;"
        f"($img | Get-Volume).DriveLetter"
    )
    try:
        out = _check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            text=True, errors="replace", timeout=60,
        ).strip()
    except Exception:
        return None
    if not out:
        return None
    letter = out.splitlines()[-1].strip()
    return letter if letter else None


def _dismount_iso(iso_path: str):
    try:
        _run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Dismount-DiskImage -ImagePath '{iso_path}'"],
            capture_output=True, timeout=30,
        )
    except Exception:
        ignored()


def _find_wim_in_mounted_iso(mount_letter: str) -> Optional[Path]:
    """sources\\install.wim, install.esd or - for builds that split the image to
    fit FAT32 - the first part of a split install.swm (install2.swm, ... follow)."""
    root = Path(f"{mount_letter}:\\sources")
    for name in ("install.wim", "install.esd", "install.swm"):
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _swm_pattern(wim_path: Path) -> str:
    """For a split image's first part (install.swm), the pattern that names all its
    parts (install*.swm) - DISM and wimlib need every part to apply it. Reading the
    edition list and sizes works on the first part alone. '' for a .wim / .esd."""
    if wim_path.suffix.lower() != ".swm":
        return ""
    return str(wim_path.parent / (wim_path.stem + "*.swm"))


# ── Image index enumeration + apply (DISM preferred, wimlib-imagex
#    fallback - matches InstallDistro.nsh's own preference order) ──────

def _dism_path() -> Optional[Path]:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    candidate = Path(windir) / "System32" / "Dism.exe"
    return candidate if candidate.is_file() else None


def _wimlib_path() -> Optional[Path]:
    candidate = TOOLS_DIR / "wimlib" / "wimlib-imagex.exe"
    return candidate if candidate.is_file() else None


def _get_image_size_bytes(wim_path: Path, index: int) -> Optional[int]:
    """Uncompressed on-disk size of a single WIM/ESD image index - the
    number DISM/wimlib actually have to write into the VHDX. Used by
    estimate_min_vhd_size_mb() so the VHD default isn't a guess (the
    original hardcoded 30000 MB regardless of what Windows edition/
    architecture was actually being applied). Tries DISM first, falls
    back to wimlib-imagex, matching the apply-step preference order."""
    dism = _dism_path()
    if dism:
        try:
            out = _check_output(
                [str(dism), "/Get-ImageInfo", f"/imagefile:{wim_path}", f"/index:{index}"],
                text=True, errors="replace", timeout=30,
            )
            m = re.search(r"Size\s*:\s*([\d,]+)\s*bytes", out)
            if m:
                return int(m.group(1).replace(",", ""))
        except Exception:
            ignored()

    wimlib = _wimlib_path()
    if wimlib:
        try:
            out = _check_output(
                [str(wimlib), "info", str(wim_path), str(index)],
                text=True, errors="replace", timeout=30,
            )
            m = re.search(r"Total Bytes:\s*([\d,]+)", out)
            if m:
                return int(m.group(1).replace(",", ""))
        except Exception:
            ignored()

    return None


def estimate_min_vhd_size_mb(wim_path: Path, index: int, q) -> Optional[int]:
    """Smallest VHD size (in MB) the applied image will actually fit in,
    plus headroom - or None if the image size couldn't be determined
    (caller should fall back to a fixed default in that case). Replaces
    the original's blind hardcoded 30000 MB: a Home edition and an
    Education/Enterprise edition of the same release can differ by
    several GB, and 30000 MB was never a real floor OR a real fit for
    either. Adds 15% for NTFS/VHDX overhead and slack for first-boot
    growth (updates, page/hiberfil files), then rounds up to the
    nearest 512 MB, with an 8192 MB absolute floor for sanity."""
    size_bytes = _get_image_size_bytes(wim_path, index)
    if not size_bytes:
        q.put({"type": "log", "text": "Could not determine the image's uncompressed "
                                       "size ahead of time - falling back to a fixed "
                                       "default VHD size."})
        return None
    raw_mb = size_bytes / (1024 * 1024)
    padded_mb = raw_mb * 1.15 + 2048  # 15% NTFS/VHDX overhead + first-boot slack
    rounded_mb = int(-(-padded_mb // 512) * 512)  # round up to nearest 512 MB
    min_mb = max(rounded_mb, 8192)
    q.put({"type": "log", "text": f"Image is ~{raw_mb:.0f} MB uncompressed - minimum "
                                   f"VHD size to fit it is {min_mb} MB."})
    return min_mb


def get_image_indices(wim_path: Path) -> List[Tuple[int, str]]:
    """Returns [(index, display_name), ...] - always call this rather
    than assuming index 1, since most real install.wim/install.esd files
    contain several editions. Tries DISM first, falls back to
    wimlib-imagex info, matching the apply-step preference order."""
    dism = _dism_path()
    if dism:
        try:
            out = _check_output(
                [str(dism), "/Get-ImageInfo", f"/imagefile:{wim_path}"],
                text=True, errors="replace", timeout=30,
            )
            results = []
            idx, name = None, None
            for line in out.splitlines():
                m_idx = re.match(r"\s*Index\s*:\s*(\d+)", line)
                m_name = re.match(r"\s*Name\s*:\s*(.+)", line)
                if m_idx:
                    idx = int(m_idx.group(1))
                elif m_name and idx is not None:
                    name = m_name.group(1).strip()
                    results.append((idx, name))
                    idx = None
            if results:
                return results
        except Exception:
            ignored()

    wimlib = _wimlib_path()
    if wimlib:
        try:
            out = _check_output(
                [str(wimlib), "info", str(wim_path)],
                text=True, errors="replace", timeout=30,
            )
            results = []
            idx, name = None, None
            for line in out.splitlines():
                m_idx = re.match(r"Index:\s*(\d+)", line)
                m_name = re.match(r"Name:\s*(.+)", line)
                if m_idx:
                    idx = int(m_idx.group(1))
                elif m_name and idx is not None:
                    results.append((idx, m_name.group(1).strip()))
                    idx = None
            if results:
                return results
        except Exception:
            ignored()

    return [(1, "(unknown - only image found)")]


def _apply_image(wim_path: Path, index: int, target_letter: str, q) -> int:
    dism = _dism_path()
    if dism:
        q.put({"type": "log", "text": "Applying image with DISM - this can take a "
                                       "long time and the progress percentage may "
                                       "not move for a while at first. Please be patient."})
        cmd = [str(dism), "/Apply-Image", f"/ImageFile:{wim_path}",
               f"/index:{index}", f"/ApplyDir:{target_letter}:\\"]
        if _swm_pattern(wim_path):
            cmd.append(f"/SWMFile:{_swm_pattern(wim_path)}")
    else:
        wimlib = _wimlib_path()
        if not wimlib:
            q.put({"type": "error", "text": "Neither Dism.exe nor the bundled "
                                             "wimlib-imagex.exe could be found."})
            return 1
        q.put({"type": "log", "text": "Dism.exe not found - applying image with "
                                       "the bundled wimlib-imagex instead. This can "
                                       "take a long time. Please be patient."})
        cmd = [str(wimlib), "apply", str(wim_path), str(index), f"{target_letter}:\\"]
        if _swm_pattern(wim_path):
            cmd.append(f"--ref={_swm_pattern(wim_path)}")

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1, creationflags=_WNOW)
    last_pct = -1
    for line in proc.stdout:
        stripped = line.rstrip()
        if not stripped:
            continue
        m = re.search(r"(\d+)(?:\.\d+)?%", stripped)
        if m:
            pct = int(m.group(1))
            if pct != last_pct:
                q.put({"type": "progress", "pct": pct, "label": f"Applying image ... {pct}%"})
                last_pct = pct
        else:
            q.put({"type": "log", "text": stripped})
    proc.wait()
    return proc.returncode


# ── Ventoy VHD-boot plugin ──────────────────────────────────────────────

def ensure_ventoy_vhdboot(drive: Path, q) -> bool:
    """Downloads and places ventoy_vhdboot.img if it isn't already on the
    drive - without this, Ventoy's boot menu has no way to boot a VHDX at
    all. Ported from InstallDistro.nsh's own download/extract/copy
    sequence (same source URL)."""
    ventoy_dir = drive / "Ventoy"
    img_path = ventoy_dir / "ventoy_vhdboot.img"
    if img_path.is_file():
        return True

    ventoy_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="uui-vhdboot-"))
    try:
        zip_path = tmp_dir / "ventoy_vhdboot.zip"
        q.put({"type": "log", "text": "Downloading Ventoy's VHD Boot plugin "
                                       "(needed once per drive to boot .vhdx files) ..."})
        req = urllib.request.Request(VENTOY_VHDBOOT_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as resp, open(zip_path, "wb") as f:
            shutil.copyfileobj(resp, f)

        extract_dir = tmp_dir / "extracted"
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(extract_dir)

        candidates = list(extract_dir.rglob("ventoy_vhdboot.img"))
        win10_based = [c for c in candidates if "Win10Based" in c.parts]
        src = (win10_based or candidates or [None])[0]
        if not src:
            q.put({"type": "error", "text": "ventoy_vhdboot.img not found inside "
                                             "the downloaded plugin zip."})
            return False
        shutil.copy2(src, img_path)
        q.put({"type": "success", "text": "Ventoy VHD Boot plugin installed."})
        return True
    except (urllib.error.URLError, OSError, zipfile.BadZipFile) as e:
        q.put({"type": "error", "text": f"Could not install Ventoy's VHD Boot plugin: {e}"})
        return False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ── Main entry point ─────────────────────────────────────────────────────

def run_install_windows_to_go(
    body: dict, q,
    ask_password_callback: Optional[Callable[[], Optional[str]]] = None,
    ask_index_callback: Optional[Callable[[List[Tuple[int, str]]], Optional[int]]] = None,
) -> None:
    """body: {
        "drive": "F:\\",
        "isoPath": "C:\\path\\to\\windows.iso",
        "category": "Windows-ISOs",   # subfolder under <drive>\\UUI\\
        "distroName": "Windows 11",
        "vhdSizeMb": 30000,           # optional; 0/omitted falls back to 30 GB
                                       # (matches the GUI slider's own floor).
                                       # A smaller explicit value is bumped up to
                                       # whatever the image actually needs, if
                                       # that's larger; a bigger one is honored.
        "vhdLabel": "Win-To-Go",      # optional
    }
    ask_index_callback is called ONLY when the image contains more than
    one edition/index - see module docstring for why this replaces both
    the original's console prompt and its silent index-1 fallback.
    """
    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    if not IS_WINDOWS:
        log("Windows To Go install is only supported on Windows (it needs "
            "diskpart and DISM/wimlib-imagex).", "error")
        q.put({"type": "done", "rc": 1})
        return

    if not drives.is_elevated():
        log("This needs to run as Administrator (diskpart requires it). "
            "Restart UUI-Python as Administrator and try again.", "error")
        q.put({"type": "done", "rc": 1})
        return

    drive_path = body.get("drive", "")
    iso_path = body.get("isoPath", "")
    category = body.get("category", "Windows-ISOs")
    distro_name = body.get("distroName", "Windows")
    # 0/unset means "auto-fit" - resolved once the image is mounted and
    # its actual size is known (see estimate_min_vhd_size_mb() below).
    vhd_size_mb_requested = int(body.get("vhdSizeMb") or 0)
    vhd_label = (body.get("vhdLabel") or "Win-To-Go")[:32]

    drive = drives.drive_root(drive_path)
    if not drive:
        log(f"Drive path not found or not mounted: {drive_path}", "error")
        q.put({"type": "done", "rc": 1})
        return
    if not guard.same_drive_or_stop(body, drive, q):
        return
    if not iso_path or not Path(iso_path).is_file():
        log(f"ISO not found: {iso_path}", "error")
        q.put({"type": "done", "rc": 1})
        return

    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", distro_name).strip("-") or "windows"
    dest_dir = drives.uui_root(drive) / category
    if not drives._ensure_drive_writable(dest_dir, drive, q, ask_password_callback):
        q.put({"type": "done", "rc": 1})
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="uui-w2g-"))
    vhdx_path = tmp_dir / f"{slug}.vhdx"
    mount_letter = None
    letter = None
    vhdx_attached = False
    tmp_vhdx = None          # the .copying file while the VHDX is copied to the drive
    rc_final = 1
    try:
        log(f"Mounting {Path(iso_path).name} ...")
        mount_letter = _mount_iso(iso_path)
        drives.mark_busy_letter(mount_letter)
        if not mount_letter:
            log(f"Could not mount {iso_path} - is it a valid ISO?", "error")
            q.put({"type": "done", "rc": 1})
            return

        wim_path = _find_wim_in_mounted_iso(mount_letter)
        if not wim_path:
            log(f"{Path(iso_path).name} doesn't contain sources\\install.wim, "
                "install.esd or install.swm - this isn't a Windows install ISO Windows "
                "To Go can use.", "error")
            q.put({"type": "done", "rc": 1})
            return

        images = get_image_indices(wim_path)
        index = images[0][0]
        if len(images) > 1:
            if ask_index_callback is None:
                log(f"This image has {len(images)} editions and no selection UI "
                    f"was wired up - defaulting to index {index} "
                    f"({images[0][1]}).", "warn")
            else:
                chosen = ask_index_callback(images)
                if chosen is None:
                    log("Cancelled.", "warn")
                    q.put({"type": "done", "rc": 2})
                    return
                index = chosen

        # Size the VHD to actually fit the chosen image rather than a
        # blind guess - vhd_size_mb_requested is 0/unset when the caller
        # wants "auto", or an explicit user-adjusted size otherwise.
        # Either way it's raised to the real minimum if it's too small;
        # a user can go bigger than the minimum, never smaller than it.
        min_size_mb = estimate_min_vhd_size_mb(wim_path, index, q)
        if vhd_size_mb_requested:
            if min_size_mb and vhd_size_mb_requested < min_size_mb:
                log(f"Requested VHD size ({vhd_size_mb_requested} MB) is smaller than "
                    f"the image needs - using {min_size_mb} MB instead.", "warn")
                vhd_size_mb = min_size_mb
            else:
                vhd_size_mb = vhd_size_mb_requested
        else:
            vhd_size_mb = min_size_mb or 30000

        letter = _create_and_attach_vhdx(vhdx_path, vhd_size_mb, vhd_label, q)
        if not letter:
            log("Failed to create/attach the virtual hard disk. This needs to run "
                "as Administrator, and Hyper-V's virtual disk service must be "
                "available.", "error")
            q.put({"type": "done", "rc": 1})
            return
        vhdx_attached = True
        drives.mark_busy_letter(letter)
        log(f"Virtual disk attached as {letter}:\\", "success")

        log(f"Applying image (index {index}) to {letter}:\\ ...")
        rc = _apply_image(wim_path, index, letter, q)
        if rc != 0:
            log(f"Image apply failed (exit code {rc}).", "error")
            q.put({"type": "done", "rc": rc})
            return
        log("Image applied.", "success")

        unattend_src = WIN_ASSETS_DIR / "AutoUnattend.xml"
        if unattend_src.is_file():
            try:
                shutil.copy2(unattend_src, Path(f"{letter}:\\unattend.xml"))
                log("Copied unattend.xml (bypasses TPM/Secure Boot/RAM checks and "
                    "OOBE prompts on first boot).")
            except OSError as e:
                log(f"Could not copy unattend.xml (non-fatal): {e}", "warn")

        log("Detaching virtual disk ...")
        if not _detach_vhdx(vhdx_path, q):
            log("Warning: could not cleanly detach the virtual disk - it may "
                "still be attached in Windows. You can detach it manually via "
                "Disk Management if needed.", "warn")
        vhdx_attached = False

        # Building the VHD takes a long time - make sure the drive is still
        # the one picked before anything is written to it.
        if not guard.same_drive_or_stop(body, drive, q):
            return
        dest_vhdx = dest_dir / f"{slug}.vhdx"
        # Written under a temporary name and renamed when complete, so an
        # interrupted copy never leaves a truncated .vhdx that looks installed.
        from uui_engine import install
        tmp_vhdx = dest_dir / (dest_vhdx.name + install.COPY_TMP_SUFFIX)
        log(f"Copying {vhdx_path.name} to the USB drive - this is a large file "
            "and may take a while over USB ...")
        size_total = vhdx_path.stat().st_size
        copied = 0
        chunk = 8 * 1024 * 1024
        last_pct = -1
        with open(vhdx_path, "rb") as src, open(tmp_vhdx, "wb") as dst:
            flusher = install.ChunkedFlusher(dst)
            while True:
                buf = src.read(chunk)
                if not buf:
                    break
                dst.write(buf)
                flusher.wrote(len(buf))
                copied += len(buf)
                if size_total:
                    pct = int(copied / size_total * 100)
                    if pct != last_pct:
                        q.put({"type": "progress", "pct": pct,
                               "label": f"Copying to drive ... {copied // (1024*1024)}/"
                                        f"{size_total // (1024*1024)} MB"})
                        last_pct = pct
            flusher.flush()
        if dest_vhdx.exists():
            dest_vhdx.unlink()
        tmp_vhdx.replace(dest_vhdx)
        log(f"Copied to {dest_vhdx}", "success")

        if not guard.same_drive_or_stop(body, drive, q):
            return
        if not ensure_ventoy_vhdboot(drive, q):
            log("The VHDX was installed, but Ventoy's VHD Boot plugin couldn't be "
                "installed automatically - the drive won't be able to boot it "
                "until that's added. See https://github.com/ventoy/vhdiso", "warn")

        install.sync_installed_txt(drive, log)
        log("Done.", "success")
        rc_final = 0
    finally:
        if vhdx_attached:
            _detach_vhdx(vhdx_path, q)
        if mount_letter:
            _dismount_iso(iso_path)
        drives.unmark_busy_letter(letter)
        drives.unmark_busy_letter(mount_letter)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        # A copy that didn't finish leaves no half-written file on the drive.
        if tmp_vhdx is not None:
            try:
                if tmp_vhdx.exists():
                    tmp_vhdx.unlink()
            except OSError:
                ignored()
    q.put({"type": "done", "rc": rc_final})
