"""
uui_engine/testboot.py - QEMU test-boot support, embedded into uui_py.py
as a tab.

Scope: QEMU download (PortableEMU), ISO listing, single-ISO test boot,
and whole-physical-drive test boot (including the is_system_disk()/
allow_write safety checks). VirtualBox whole-drive boot and the LAN/
browser share stack (websockify proxy, noVNC, remote VM session) are out
of scope for this tab. The drive and physical disk number needed here
are already known from whatever's selected in Step 1 - see uui_py.py's
selected-drive dict (a plain dict with a "disk_num" key on Windows, set
by drives.list_drives() - there's no dedicated accessor function).

Linux support: QEMU discovery, hardware-acceleration detection, RAM
autodetection, OVMF firmware lookup, disk-partition-style detection, and
the is-this-the-system-disk safety check all have real Linux branches
alongside the Windows ones. Two things stay Windows-only on purpose:
  - run_download_portableemu(): there's no portable Linux QEMU zip to
    fetch - a Linux QEMU build is dynamically linked against ~35 shared
    libraries and glibc-version-specific in a way the Windows build
    isn't, so redistributing one wouldn't actually be portable across
    distros. Linux instead gets a
    distro-aware install-command hint (apt/dnf/pacman/zypper/apk) from
    _qemu_install_hint() when QEMU isn't found on PATH.
  - Windows-To-Go whole-drive boot's OVMF-from-PortableEMU convention
    doesn't apply on Linux - _find_ovmf_firmware() instead checks the
    handful of paths distro packages actually install OVMF to
    (/usr/share/OVMF, /usr/share/edk2, /usr/share/qemu).
"""

from __future__ import annotations
from .errlog import ignored

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

from uui_engine import drives
from uui_engine.install import _format_eta

IS_WINDOWS = sys.platform.startswith("win")
IS_LINUX = sys.platform.startswith("linux")

USER_AGENT = "UUI-Python/1.0 (+https://pendrivelinux.com)"

# Same self-hosted QEMU-for-Windows zip YUMI Py's PortableEMU feature uses -
# it's a generic qemu-system-x86_64 + qemu-img build, nothing YUMI-specific,
# so there's no reason to host a second copy of it here.
PORTABLEEMU_ZIP_URL = "https://yumiusb.com/?cd_download=YUMI/PortableEMU-qemu-windows.zip"


# ─────────────────────────────────────────────────────────────────────────
# Download plumbing (resume/cancel/416-handling for the QEMU zip above)
# ─────────────────────────────────────────────────────────────────────────

class DownloadError(Exception):
    pass


class DownloadCancelled(Exception):
    pass


def download_to_file(url: str, tmp_path: Path, q, label: str = "",
                      cancel_event: Optional[threading.Event] = None) -> None:
    label = label or tmp_path.name
    resume_from = tmp_path.stat().st_size if tmp_path.exists() else 0
    headers = {"User-Agent": USER_AGENT}
    if resume_from > 0:
        headers["Range"] = f"bytes={resume_from}-"

    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code == 416:
            cr = e.headers.get("Content-Range", "") if e.headers else ""
            total = int(cr.rsplit("/", 1)[-1]) if "/" in cr else None
            if total is not None and resume_from == total:
                q.put({"type": "log", "text": f"{label} was already fully downloaded."})
                return
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"{label}: stale partial download - cleared, retry now") from e
        if e.code in (404, 403, 410):
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"HTTP {e.code} - {label} isn't available at that URL anymore") from e
        raise DownloadError(f"HTTP {e.code} fetching {label}") from e
    except urllib.error.URLError as e:
        raise DownloadError(f"{label}: {e.reason}") from e

    with resp:
        if resume_from > 0 and resp.status == 206:
            cr = resp.headers.get("Content-Range", "")
            total_bytes = int(cr.rsplit("/", 1)[-1]) if "/" in cr else 0
            mode, downloaded = "ab", resume_from
            q.put({"type": "log", "text": f"Resuming {label} from {resume_from // (1024*1024)} MB..."})
        else:
            total_bytes = int(resp.headers.get("Content-Length", 0) or 0)
            mode, downloaded = "wb", 0

        last_pct = -1
        # Speed/ETA count only bytes moved in THIS session: a resumed download starts
        # with `downloaded` already at resume_from, which would otherwise inflate the
        # rate and give a bogus "time left".
        session_start = downloaded
        t0 = time.monotonic()
        last_ui = 0.0
        with open(tmp_path, mode) as f:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled()
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if total_bytes:
                    pct = int(downloaded * 100 / total_bytes)
                    now = time.monotonic()
                    if pct != last_pct and now - last_ui >= 0.25:
                        last_pct, last_ui = pct, now
                        lbl = f"{label} ... {downloaded // (1024*1024)}/{total_bytes // (1024*1024)} MB"
                        elapsed = now - t0
                        moved = downloaded - session_start
                        if elapsed >= 2 and moved > 0:
                            speed = moved / elapsed
                            lbl += f" - {speed / (1024 * 1024):.0f} MB/s"
                            eta = _format_eta((total_bytes - downloaded) / speed)
                            if eta:
                                lbl += f" - {eta} left"
                        # "label" is what the progress line reads; "text" kept for any old consumer.
                        q.put({"type": "progress", "pct": pct, "label": lbl, "text": lbl})
    q.put({"type": "log", "text": f"{label} downloaded."})


# ─────────────────────────────────────────────────────────────────────────
# QEMU discovery + host capability probing
# ─────────────────────────────────────────────────────────────────────────

def _popen(cmd, **kw) -> subprocess.Popen:
    """Was a standalone copy of subprocess.Popen with no env cleaning at
    all - meaning every process this module launches (QEMU chief among
    them - a large, heavily dynamically-linked binary, ~35 shared libs)
    inherited PyInstaller's LD_LIBRARY_PATH
    override unfiltered on a compiled Linux build, unconditionally, with
    no sys.__compiled__-style check to even attempt filtering it out.
    Now routes through drives.py's (correctly PyInstaller-aware, see
    that module's _clean_subprocess_env()) env cleaning instead of
    duplicating it a second time with the same bug two modules had
    independently."""
    if IS_WINDOWS:
        kw.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    kw = drives._with_clean_env(kw)
    return subprocess.Popen(cmd, **kw)


def _check_output(cmd, **kw) -> str:
    if IS_WINDOWS:
        kw.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    kw = drives._with_clean_env(kw)
    return subprocess.check_output(cmd, **kw)


def find_qemu_binary(drive_path: Optional[Path] = None) -> Optional[Path]:
    """System QEMU on PATH first; otherwise a bundled copy at
    <drive>\\PortableEMU\\qemu-windows\\ on Windows, or
    <drive>/PortableEMU/qemu-linux/ on Linux - see _qemu_install_hint()
    for what happens when neither is found."""
    name = "qemu-system-x86_64.exe" if IS_WINDOWS else "qemu-system-x86_64"
    system_bin = shutil.which(name)
    if system_bin:
        return Path(system_bin)
    if drive_path is not None:
        subdir = "qemu-windows" if IS_WINDOWS else "qemu-linux"
        candidate = Path(drive_path) / "PortableEMU" / subdir / name
        if candidate.is_file():
            return candidate
    return None


def disk_partition_style(disk_identifier) -> str:
    """'GPT' or 'MBR', '' if undetermined. disk_identifier is a Windows
    physical disk number (int) or a Linux block device path (str, e.g.
    '/dev/sdb') - see is_system_disk()'s docstring for why the two
    platforms use different identifier shapes here."""
    if IS_WINDOWS:
        try:
            out = _check_output(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-Disk -Number {int(disk_identifier)}).PartitionStyle"],
                text=True, errors="replace", timeout=8)
            style = out.strip().upper()
            return style if style in ("GPT", "MBR") else ""
        except Exception:
            return ""
    try:
        out = _check_output(["lsblk", "-dno", "PTTYPE", str(disk_identifier)],
                             text=True, errors="replace", timeout=8).strip()
        if out == "gpt":
            return "GPT"
        if out in ("dos", "mbr"):
            return "MBR"
        return ""
    except Exception:
        return ""


def hw_accel_available() -> bool:
    """Windows Hypervisor Platform (WHPX) on Windows, /dev/kvm readable+
    writable on Linux - the two hardware-acceleration backends QEMU can
    use on each platform. Named generically (not whpx_available) since
    it's genuinely a cross-platform yes/no, not a Windows-specific
    check with a Linux bolt-on."""
    if IS_WINDOWS:
        try:
            out = _check_output(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-WindowsOptionalFeature -Online -FeatureName HypervisorPlatform).State"],
                text=True, errors="replace", timeout=15).strip()
            return out == "Enabled"
        except Exception:
            return False
    dev = Path("/dev/kvm")
    return dev.exists() and os.access(dev, os.R_OK | os.W_OK)


# Old name kept as an alias in case anything still imports it directly.
whpx_available = hw_accel_available


def cpu_ram_autodetect() -> Tuple[int, int]:
    cores = max(1, (os.cpu_count() or 2) - 1)
    total_mb = 4096
    if IS_WINDOWS:
        try:
            out = _check_output(
                ["powershell", "-NoProfile", "-Command",
                 "[math]::Floor((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1MB)"],
                text=True, errors="replace", timeout=15).strip()
            total_mb = int(out)
        except Exception:
            ignored()
    else:
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal"):
                        total_mb = int(line.split()[1]) // 1024
                        break
        except Exception:
            ignored()
    mem_mb = min(8192, (total_mb * 3) // 4)
    return cores, mem_mb


def _qemu_base_cmd(qemu_bin: Path) -> List[str]:
    cores, mem_mb = cpu_ram_autodetect()
    hw_ok = hw_accel_available()
    if hw_ok:
        accel = (["--accel", "whpx,kernel-irqchip=off"] if IS_WINDOWS
                  else ["--accel", "kvm"])
    else:
        accel = ["--accel", "tcg,thread=multi"]
    return [str(qemu_bin), "-machine", "q35", *accel, "-smp", str(cores), "-m", str(mem_mb)]


def _find_ovmf_firmware(qemu_bin: Path) -> Optional[Path]:
    """OVMF.fd (UEFI firmware) for GPT/UEFI-only drives. On Windows this
    ships right next to qemu-system-x86_64.exe in the PortableEMU bundle,
    so that's the only place checked. On Linux there's no equivalent
    bundle to look in (see _qemu_install_hint() - Linux relies on a
    system QEMU install, not a bundled one) - OVMF instead comes from
    whichever of these package layouts the distro uses, checked in
    order (Debian/Ubuntu, Fedora, Arch, openSUSE)."""
    if IS_WINDOWS:
        candidate = qemu_bin.parent / "OVMF.fd"
        return candidate if candidate.is_file() else None
    for candidate in (
        Path("/usr/share/OVMF/OVMF_CODE.fd"),
        Path("/usr/share/edk2/ovmf/OVMF_CODE.fd"),
        Path("/usr/share/edk2-ovmf/x64/OVMF_CODE.fd"),
        Path("/usr/share/qemu/OVMF.fd"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _qemu_install_hint() -> str:
    """Best-effort, distro-aware install command for when QEMU isn't
    found - package manager presence is a reasonable proxy for distro
    family, but this is a convenience hint, not a guarantee."""
    if IS_WINDOWS:
        return ("Make sure a PortableEMU\\qemu-windows folder is present on the "
                "drive (e.g. F:\\PortableEMU\\qemu-windows\\qemu-system-x86_64.exe).")
    if shutil.which("dnf"):
        cmd = "sudo dnf install qemu-kvm"
    elif shutil.which("pacman"):
        cmd = "sudo pacman -S qemu-full"
    elif shutil.which("zypper"):
        cmd = "sudo zypper install qemu-kvm"
    elif shutil.which("apk"):
        cmd = "sudo apk add qemu-system-x86_64"
    elif shutil.which("apt") or shutil.which("apt-get"):
        cmd = "sudo apt install qemu-system-x86 qemu-kvm"
    else:
        cmd = "install qemu-system-x86_64 via your distro's package manager"
    return (f"Try: {cmd}\n\n"
            "Or place a portable build at <drive>/PortableEMU/qemu-linux/"
            "qemu-system-x86_64 if you'd rather not install a system package.")


# ─────────────────────────────────────────────────────────────────────────
# PortableEMU download+install - Windows only. On Linux there's no
# portable QEMU zip to fetch (see this module's docstring above for why:
# it's dynamically linked against ~35 shared libraries and glibc-version-
# specific in a way the Windows build isn't, so redistributing one
# wouldn't actually be portable across distros).
# ─────────────────────────────────────────────────────────────────────────

def _run_download_portableemu_inner(drive_path: Path, q,
                              cancel_event: Optional[threading.Event] = None) -> int:
    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    if not IS_WINDOWS:
        log("There's no portable QEMU download for Linux - install it as a "
            "system package instead:", "warn")
        log(_qemu_install_hint())
        return 2

    drive = Path(drive_path)
    if not drive.exists():
        log(f"Drive path not found: {drive_path}", "error")
        return 1

    tmp_dir = Path(tempfile.mkdtemp(prefix="uui-portableemu-"))
    tmp_zip = tmp_dir / "PortableEMU-qemu-windows.zip.part"
    try:
        log("Downloading PortableEMU (QEMU for Windows) ...")
        try:
            download_to_file(PORTABLEEMU_ZIP_URL, tmp_zip, q,
                              label="PortableEMU-qemu-windows.zip", cancel_event=cancel_event)
        except DownloadCancelled:
            log("Download cancelled.", "warn")
            return 2
        except DownloadError as e:
            log(f"Download failed: {e}", "error")
            return 1

        if not zipfile.is_zipfile(tmp_zip):
            log("The download didn't return a valid zip file. Try again, or "
                "get it manually: https://yumiusb.com/yumi_py", "error")
            return 1

        log("Extracting PortableEMU-qemu-windows.zip ...")
        extract_dir = tmp_dir / "extracted"
        with zipfile.ZipFile(tmp_zip) as zf:
            zf.extractall(extract_dir)

        name = "qemu-system-x86_64.exe"
        matches = list(extract_dir.rglob(name))
        if not matches:
            log(f"{name} not found inside the downloaded zip.", "error")
            return 1

        dest = drive / "PortableEMU" / "qemu-windows"
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(matches[0].parent, dest)

        if (dest / name).is_file():
            log(f"QEMU installed to {dest}", "success")
            return 0
        log(f"Copy finished but {name} is missing from {dest}.", "error")
        return 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ─────────────────────────────────────────────────────────────────────────
# ISO catalog - UUI/Ventoy drives just have ISO files sitting on them, so
# this is a plain recursive scan.
# ─────────────────────────────────────────────────────────────────────────

_SKIP_DIRS = {"PortableEMU", "UUI-TestBoot", "System Volume Information", "ventoy", "$RECYCLE.BIN"}


def list_isos_on_drive(drive_path: Path, max_depth: int = 3) -> List[Path]:
    drive = Path(drive_path)
    out: List[Path] = []

    def _walk(d: Path, depth: int):
        try:
            entries = list(d.iterdir())
        except OSError:
            return
        for e in entries:
            if e.is_dir():
                if e.name in _SKIP_DIRS or depth >= max_depth:
                    continue
                _walk(e, depth + 1)
            elif e.suffix.lower() == ".iso":
                out.append(e)

    _walk(drive, 0)
    return sorted(out)


# ─────────────────────────────────────────────────────────────────────────
# Safety checks: is_system_disk() / is_ventoy_prepared_drive(). Needed
# because this module has whole-drive write access.
# ─────────────────────────────────────────────────────────────────────────

def is_system_disk(disk_identifier) -> Tuple[bool, str]:
    """Returns (blocked, reason). blocked=True in two genuinely different
    cases the caller's log message needs to distinguish, rather than
    reporting both identically as "looks like the system disk":

      1. The platform-specific check confirmed it IS the boot/system
         disk - a real match.
      2. The check itself failed/errored for some reason (no output,
         command error, disk not found, etc.) - we couldn't verify
         either way, so this fails CLOSED (blocks) rather than silently
         proceeding onto an unverified disk. This case matters to
         distinguish because if whole-drive test boot seems to
         mysteriously refuse a drive you know is a plain USB stick, THIS
         is almost certainly why - something is preventing the check
         from running or returning cleanly for that disk, not an actual
         system-disk match.

    A false positive here (refusing a legitimate USB drive) is far
    preferable to a false negative (writing to the live boot disk), so
    both cases block - but only case 1 is a real, confirmed detection.

    disk_identifier is a Windows physical disk number (int) or a Linux
    block device path (str, e.g. '/dev/sdb') - Windows numbers disks
    directly; Linux has no equivalent numbering, the device path itself
    already identifies the disk, so there's nothing to convert."""
    if IS_WINDOWS:
        try:
            out = _check_output(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"$d = Get-Disk -Number {int(disk_identifier)} -ErrorAction Stop; "
                 "if ($d.IsBoot -or $d.IsSystem) {'yes'} else {'no'}"],
                text=True, errors="replace", timeout=8).strip()
            result = out.splitlines()[-1].strip().lower() if out else ""
            if result == "yes":
                return True, f"Disk {disk_identifier} is confirmed as this Windows install's boot/system disk."
            if result == "no":
                return False, ""
            return True, (f"Get-Disk returned unexpected output for disk {disk_identifier} "
                           f"({out!r}) - couldn't confirm it's safe.")
        except Exception as exc:
            return True, (f"Couldn't check whether disk {disk_identifier} is the system disk "
                           f"(Get-Disk failed: {exc}) - blocking to be safe rather than "
                           f"guessing. If you're sure disk {disk_identifier} is your USB drive, "
                           f"check that PowerShell's Get-Disk works for it from an "
                           f"elevated prompt: powershell Get-Disk -Number {disk_identifier}")

    target = str(disk_identifier)
    target_name = Path(target).name  # e.g. "/dev/sdb" -> "sdb"
    checked_any = False
    for mountpoint in ("/", "/boot", "/boot/efi"):
        disk_name = _linux_disk_for_mountpoint(mountpoint)
        if disk_name is None:
            continue
        checked_any = True
        if disk_name == target_name:
            return True, (f"{target} is confirmed as the disk backing {mountpoint} on "
                           f"this system - refusing to treat it as a plain USB drive.")
    if not checked_any:
        return True, (f"Couldn't determine which disk backs / (or /boot) to compare "
                       f"against {target} - blocking to be safe rather than guessing. "
                       f"Check that 'findmnt' and 'lsblk' work on this system: "
                       f"findmnt -no SOURCE /")
    return False, ""


def _linux_disk_for_mountpoint(mountpoint: str) -> Optional[str]:
    """Parent disk device name (no /dev/ prefix, e.g. 'sda') backing the
    filesystem mounted at `mountpoint`, or None if it can't be
    determined (mountpoint doesn't exist / isn't a separate mount /
    lookup tools unavailable) - is_system_disk() treats None as "unable
    to check this one", not as "safe"."""
    src = ""
    try:
        src = _check_output(["findmnt", "-no", "SOURCE", mountpoint],
                             text=True, errors="replace", timeout=5).strip()
    except Exception:
        ignored()
    if not src:
        try:
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == mountpoint:
                        src = parts[0]
                        break
        except OSError:
            return None
    if not src or not src.startswith("/dev/"):
        return None
    try:
        pk = _check_output(["lsblk", "-no", "PKNAME", src],
                            text=True, errors="replace", timeout=5).strip()
        if pk:
            return pk
    except Exception:
        ignored()
    # Fallback if lsblk itself isn't available/failed: strip a trailing
    # partition number, handling both sdaN and nvme0n1pN device naming.
    part_name = src.rsplit("/", 1)[-1]
    m = re.match(r"^(.*?)p?\d+$", part_name)
    return m.group(1) if m else part_name


def is_ventoy_prepared_drive(drive_path: Optional[Path]) -> bool:
    """True if drive_path has Ventoy's own "ventoy" folder at its root -
    the marker prepare.py's install/update step always leaves behind, and
    the same folder name list_isos_on_drive() already skips over above.

    This is what lets whole-drive test boot default persistence writes to
    ON without the user having to find and tick a checkbox first: Ventoy
    itself needs to write back to the drive as part of a normal boot (its
    own env/state, not just casper persistence), so a strictly read-only
    whole-drive boot of a genuine UUI/Ventoy drive doesn't just skip
    persistence - it doesn't reliably boot at all. A drive that DOESN'T
    have this marker gets no such default; it stays read-only until the
    user opts in by hand."""
    if not drive_path:
        return False
    try:
        return (Path(drive_path) / "ventoy").is_dir()
    except OSError:
        return False


# ─────────────────────────────────────────────────────────────────────────
# Local (visible-window) test boot - QEMU: single ISO
# ─────────────────────────────────────────────────────────────────────────

def _run_test_boot_iso_qemu_inner(iso_path: Path, drive_path: Optional[Path], q) -> int:
    def log(msg, typ="log", pct=None):
        d = {"type": typ, "text": msg}
        if pct is not None:
            d["pct"] = pct
        q.put(d)

    qemu_bin = find_qemu_binary(drive_path)
    if not qemu_bin:
        log("qemu-system-x86_64 not found. " + _qemu_install_hint(), "error")
        return 1
    if not Path(iso_path).is_file():
        log(f"ISO not found: {iso_path}", "error")
        return 1

    cmd = _qemu_base_cmd(qemu_bin) + [
        "-drive", f"file={iso_path},if=none,id=cd0,format=raw,media=cdrom,readonly=on",
        "-device", "ide-cd,drive=cd0,bus=ide.0,bootindex=0",
        "-netdev", "user,id=n1", "-device", "virtio-net,netdev=n1",
        "-usb", "-device", "usb-tablet",
    ]
    log(f"Launching QEMU for {Path(iso_path).name} ...", pct=50)
    try:
        _popen(cmd)
    except Exception as exc:
        log(f"Failed to launch QEMU: {exc}", "error")
        return 1
    log("QEMU window opened - close it when you're done testing.", "success", pct=100)
    return 0


# ─────────────────────────────────────────────────────────────────────────
# Local (visible-window) test boot - QEMU: WHOLE physical drive
# ─────────────────────────────────────────────────────────────────────────

def _run_test_boot_drive_qemu_inner(disk_identifier, drive_path: Optional[Path], allow_write: bool, q) -> int:
    """disk_identifier: Windows physical disk number (int) or Linux block
    device path (str, e.g. '/dev/sdb') - see is_system_disk()'s
    docstring for why the two platforms use different shapes here."""
    def log(msg, typ="log", pct=None):
        d = {"type": typ, "text": msg}
        if pct is not None:
            d["pct"] = pct
        q.put(d)

    blocked, reason = is_system_disk(disk_identifier)
    if blocked:
        log(reason, "error")
        return 1

    qemu_bin = find_qemu_binary(drive_path)
    if not qemu_bin:
        log("qemu-system-x86_64 not found. " + _qemu_install_hint(), "error")
        return 1

    raw_path = (f"\\\\.\\PhysicalDrive{int(disk_identifier)}" if IS_WINDOWS
                else str(disk_identifier))
    style = disk_partition_style(disk_identifier)
    log(f"Detected partition style: {style or 'unknown'}")

    cmd = _qemu_base_cmd(qemu_bin)
    if style == "GPT":
        # UEFI boot needs OVMF firmware - see _find_ovmf_firmware() for
        # where that comes from on each platform. Fall back to BIOS boot
        # if it's missing rather than failing outright - most Ventoy
        # drives are hybrid BIOS+UEFI anyway.
        ovmf = _find_ovmf_firmware(qemu_bin)
        if ovmf:
            cmd += ["-bios", str(ovmf)]
        else:
            hint = ("next to qemu-system-x86_64.exe" if IS_WINDOWS
                     else "in /usr/share/OVMF, /usr/share/edk2, or /usr/share/qemu "
                          "(try: sudo apt install ovmf / sudo dnf install edk2-ovmf)")
            log(f"OVMF firmware not found {hint} - falling back to BIOS boot "
                "(GPT/UEFI-only drives may not boot this way).", "warn")

    drive_flag = f"file={raw_path},format=raw,media=disk" + ("" if allow_write else ",readonly=on")
    cmd += [
        "-drive", drive_flag,
        "-netdev", "user,id=n1", "-device", "virtio-net,netdev=n1",
        "-usb", "-device", "usb-tablet",
    ]
    if allow_write:
        log(f"Launching QEMU against {raw_path} - WRITABLE (persistence enabled), "
            "changes made during this session will be saved back to the drive.", pct=50)
    else:
        log(f"Launching QEMU against {raw_path} (read-only - this is a boot test, "
            "not a copy; enable the persistence checkbox first if you need writes).", pct=50)
    try:
        _popen(cmd)
    except Exception as exc:
        log(f"Failed to launch QEMU: {exc}", "error")
        return 1
    log("QEMU window opened - close it when you're done testing.", "success", pct=100)
    return 0


# ─────────────────────────────────────────────────────────────────────────
# Public wrappers - uui_py.py's _run_job()/_poll_job() (shared by every
# other engine module: install.py, prepare.py, wipe.py, wintogo.py) only
# stops polling and re-enables the UI once it sees a
# {"type": "done", "rc": N} message, so each _inner function above gets a
# thin wrapper here that adds that final message.
# ─────────────────────────────────────────────────────────────────────────

def run_download_portableemu(drive_path: Path, q,
                              cancel_event: Optional[threading.Event] = None) -> int:
    rc = _run_download_portableemu_inner(drive_path, q, cancel_event=cancel_event)
    q.put({"type": "done", "rc": rc})
    return rc


def run_test_boot_iso_qemu(iso_path: Path, drive_path: Optional[Path], q) -> int:
    rc = _run_test_boot_iso_qemu_inner(iso_path, drive_path, q)
    q.put({"type": "done", "rc": rc})
    return rc


def run_test_boot_drive_qemu(disk_identifier, drive_path: Optional[Path], allow_write: bool, q) -> int:
    rc = _run_test_boot_drive_qemu_inner(disk_identifier, drive_path, allow_write, q)
    q.put({"type": "done", "rc": rc})
    return rc
