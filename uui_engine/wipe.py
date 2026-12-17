"""
uui_engine/wipe.py — full-disk wipe/reformat for UUI-Python.

Windows path: split create/format diskpart scripts with a
_wait_for_disk_volume() pause between them and a retryable-exit-code
table (_diskpart_rc_hint), which works around a widely-reported diskpart
race ("There is no volume selected" right after "create partition
primary") — rather than UUI.nsi's own single-script diskpartwipe.txt
approach, which doesn't have that race fix.

Pre-wipe safety guards, matching UUI.nsi's WipeDrive function: never wipe
the booted system drive, never wipe a drive containing
\\windows\\system32, never wipe a drive with an excludedrive.txt marker.
Default exFAT label is "UUI".

SAFETY: every wipe is gated by guard.guard_job_target() against
body["fingerprint"] - the fingerprint of the drive the user confirmed (see
guard.py). It works with or without a serial number, is fail-closed (no
fingerprint = refuse), and also refuses the system disk, the disk UUI-Python
runs from and any drive carrying a UUIDRV / YUMIDRV / APPND marker. On Linux
the root script re-checks the identity again after the pkexec/sudo prompt.

The Linux path (parted/fdisk + mkfs.exfat, via the sudo/pkexec elevation
flow) is "wipe+exFAT-format a Linux block device" - not
Windows/diskpart-specific in any way, apart from the label default.
"""

from __future__ import annotations
from .errlog import ignored

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional, Tuple

from . import drives, guard, protect

IS_WINDOWS = drives.IS_WINDOWS


# ── diskpart exit-code hints (Windows) ──────────────────────────────────
_DISKPART_HRESULT_HINTS = {
    0x80070015: (
        "The drive wasn't ready yet (still settling after being selected - "
        "common with USB card readers). Retrying...",
        True,
    ),
    0x80070005: (
        "Access denied - close any Explorer window, other program, or "
        "backup/antivirus tool that has the drive open, then try again.",
        False,
    ),
    0x80070013: (
        "The drive is write-protected (check for a physical lock switch on "
        "the card/drive, or its adapter).",
        False,
    ),
    0x8007001F: (
        "A device attached to the system is not functioning - try a "
        "different USB port, cable, or card reader.",
        False,
    ),
}


def _diskpart_rc_hint(rc: int) -> Tuple[str, bool]:
    entry = _DISKPART_HRESULT_HINTS.get(rc & 0xFFFFFFFF if rc < 0 else rc)
    if entry:
        return entry
    return (f"diskpart exited {rc}.", False)


def _wait_for_disk_volume(disk_num, timeout: float = 8.0, interval: float = 0.4) -> bool:
    """Poll until Windows has actually enumerated a volume on this disk —
    works around a diskpart race where 'create partition primary' can
    report success before the volume is registered, causing an
    immediately-following 'format' to fail with 'There is no volume
    selected' even though the partition itself is fine."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            out = drives._check_output(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-Partition -DiskNumber {int(disk_num)} "
                 f"-ErrorAction SilentlyContinue | "
                 f"Get-Volume -ErrorAction SilentlyContinue).UniqueId"],
                text=True, errors="replace", timeout=5)
            if out.strip():
                return True
        except Exception:
            ignored()
        time.sleep(interval)
    return False


# ── Safety guards (ported from UUI.nsi's WipeDrive) ─────────────────────

def wipe_safety_check(drive_letter: str, boot_dir: Path) -> Optional[str]:
    """Returns an error string if wiping should be refused, or None if
    it's safe to proceed. Mirrors UUI.nsi's three WipeDrive guards."""
    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\").upper()
    if drive_letter.rstrip(":\\").upper() + ":" == sys_drive + ":":
        return f"Cannot wipe ({drive_letter}) - it appears to be the booted system drive."
    if (boot_dir / "windows" / "system32").exists() or (boot_dir / "Windows" / "System32").exists():
        return f"Cannot wipe ({drive_letter}) - it contains a Windows\\System32 directory."
    _marker = protect.lock_marker_name(str(boot_dir))
    if _marker:
        _why = ("it holds an installed OS image" if protect.is_os_image_marker(_marker)
                else "it protects the drive from being erased")
        return (f"Cannot wipe ({drive_letter}) - a {_marker} file was found on this drive "
                f"({_why}). Delete that file first if you really want to erase it.")
    if (boot_dir / "excludedrive.txt").exists():
        return f"Cannot wipe ({drive_letter}) - an excludedrive.txt marker was found on this drive."
    return None


def _run_diskpart_script(lines, q, max_attempts=3) -> int:
    """Write `lines` to a temp .txt and run `diskpart /S` against it,
    retrying (with backoff) on exit codes _diskpart_rc_hint marks as
    worth retrying."""
    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    fd, tmp_path = tempfile.mkstemp(suffix=".txt", prefix="uuiparts-")
    try:
        with os.fdopen(fd, "w", newline="") as f:
            f.write("\r\n".join(lines) + "\r\n")
        rc = 1
        for attempt in range(1, max_attempts + 1):
            proc = drives._popen(
                ["diskpart", "/S", tmp_path],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1)
            for line in proc.stdout:
                stripped = line.rstrip()
                if stripped:
                    q.put({"type": "log", "text": stripped})
            proc.wait()
            rc = proc.returncode
            if rc == 0:
                return 0
            hint, retryable = _diskpart_rc_hint(rc)
            if retryable and attempt < max_attempts:
                log(f"{hint} (attempt {attempt}/{max_attempts})", "warn")
                time.sleep(3)
                continue
            log(hint, "error")
            return rc
        return rc
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            ignored()


def run_wipe(body: dict, q, ask_password_callback=None):
    """body: device (drive letter on Windows, /dev/sdX on Linux),
    fingerprint (the confirmed drive's identity - see guard.py), label, fs."""
    device = body.get("device", "")
    label = body.get("label", "UUI")

    def log(msg, typ="log"):
        q.put({"type": typ, "text": msg})

    if IS_WINDOWS:
        drive_letter = device.replace("/", "").replace("\\", "").rstrip()
        if not drive_letter.endswith(":"):
            drive_letter += ":"
        letter_only = drive_letter[0]
        fs = body.get("fs", "exFAT")

        boot_dir = Path(drive_letter + "\\")
        refusal = wipe_safety_check(drive_letter, boot_dir)
        if refusal:
            log(refusal, "error")
            q.put({"type": "done", "rc": 1})
            return

        # Identity + protection, fail-closed, from the fingerprint the user
        # confirmed (disk number, size, model, serial / signature when exposed,
        # bus). The drive letter must resolve to that same physical disk RIGHT
        # NOW; there is deliberately NO fallback to a cached disk number, and
        # it does not depend on the drive exposing a serial number.
        live_fp = guard.guard_job_target(body, q, letter=drive_letter, erase=True)
        if live_fp is None:
            return
        disk_num = int(live_fp["disk"])
        log(f"Wipe target: {drive_letter} = {guard.describe_target(live_fp)}")

        create_lines = [
            f"sel disk {disk_num}",
            "clean",
            "convert mbr",
            "create partition primary",
            "active",
            "exit",
        ]
        format_lines = [
            f"sel disk {disk_num}",
            "sel partition 1",
            f"format fs={fs} quick label={label}",
            f"assign letter={letter_only}",
            "exit",
        ]

        log(f"Running diskpart on Disk {disk_num} (letter {letter_only}:) ...")
        log("WARNING: EVERYTHING ON THE WHOLE DISK WILL BE ERASED, INCLUDING ANY OTHER PARTITIONS ON IT.", "warn")

        rc = _run_diskpart_script(create_lines, q)
        if rc == 0:
            if not _wait_for_disk_volume(disk_num):
                log("Windows hasn't registered the new partition's "
                    "volume yet - proceeding anyway.", "warn")
            rc = _run_diskpart_script(format_lines, q)
        if rc == 0:
            log(f"Drive wiped and formatted as {fs}.", "success")
        q.put({"type": "done", "rc": rc})
        return

    # Linux path
    if not device:
        log("No device specified.", "error")
        q.put({"type": "done", "rc": 1})
        return

    if protect.device_is_boot_backing(device):
        log(f"{device} is the drive this system is running from - refusing to wipe it.", "error")
        q.put({"type": "done", "rc": 1})
        return

    # Same-disk pin + protection, fail-closed (the root script re-checks
    # size/serial/WWN/signature again after the password prompt).
    live_fp = guard.guard_job_target(body, q, device=device, erase=True)
    if live_fp is None:
        return
    log(f"Wipe target: {guard.describe_target(live_fp)}")

    qdev = json.dumps(device)
    qlabel = json.dumps(label)
    script = f"""\
set -uo pipefail

echo "Unmounting {device} partitions ..."
for PART in {device}[0-9]* {device}p[0-9]*; do
    [ -b "$PART" ] || continue
    umount -l "$PART" 2>/dev/null || true
done
sleep 1

echo "Wiping partition table on {device} ..."
if command -v wipefs >/dev/null 2>&1; then
    wipefs -a {qdev} 2>&1
else
    dd if=/dev/zero of={qdev} bs=1M count=1 conv=fsync 2>/dev/null || true
    SIZE=$(blockdev --getsize64 {qdev} 2>/dev/null || echo 0)
    if [ "$SIZE" -gt 2097152 ]; then
        dd if=/dev/zero of={qdev} bs=1M count=1 seek=$(( SIZE/1048576 - 1 )) conv=fsync 2>/dev/null || true
    fi
fi

echo "Creating new MBR partition table ..."
if command -v parted >/dev/null 2>&1; then
    parted -s {qdev} mklabel msdos mkpart primary 1MiB 100% 2>&1
elif command -v fdisk >/dev/null 2>&1; then
    printf 'o\\nn\\np\\n1\\n\\n\\nw\\n' | fdisk {qdev} 2>&1
else
    echo "ERROR: Neither parted nor fdisk found." >&2
    exit 1
fi

partprobe {qdev} 2>/dev/null || blockdev --rereadpt {qdev} 2>/dev/null || true
udevadm settle --timeout=10 2>/dev/null || true
sleep 2

PART=""
for CANDIDATE in {device}1 {device}p1; do
    [ -b "$CANDIDATE" ] && PART="$CANDIDATE" && break
done
if [ -z "$PART" ]; then
    echo "ERROR: Could not find partition on {device} after partitioning." >&2
    exit 1
fi
echo "Partition: $PART"

echo "Formatting $PART as exFAT (label: {label}) ..."
if command -v mkfs.exfat >/dev/null 2>&1; then
    mkfs.exfat -n {qlabel} "$PART" 2>&1
elif command -v mkexfatfs >/dev/null 2>&1; then
    mkexfatfs -n {qlabel} "$PART" 2>&1
else
    echo "ERROR: mkfs.exfat not found. Install exfatprogs or exfat-utils:" >&2
    echo "  Ubuntu/Debian: sudo apt install exfatprogs" >&2
    echo "  Fedora:        sudo dnf install exfatprogs" >&2
    echo "  Arch:          sudo pacman -S exfatprogs" >&2
    exit 1
fi

echo "Drive wiped and formatted as exFAT."
"""
    script = guard.inject_linux_guard(script, device, body.get("fingerprint"))
    rc = drives.sudo_script(script, q, ask_password_callback)
    q.put({"type": "done", "rc": rc})
