"""
uui_engine/guard.py - fail-closed "is this still the drive the user confirmed?"
gate for every destructive job (Prepare, Wipe, OS image).

Ported from YUMI Py's fingerprint / target-guard code.

ONE description of "which physical disk did the user confirm", captured when
the user picks/confirms it and re-checked by the worker right before anything
destructive happens. Every check here is FAIL-CLOSED: a field that was known at
confirmation and can't be read (or differs) now blocks the job - "couldn't read
it" is never treated as "it matches". It works with or without a serial number
(many USB bridge chips expose none): disk number, size, model, disk signature,
bus and partition count are compared too.

A fingerprint is a plain dict (it travels in the job body):
  platform   "windows" | "linux"
  disk       Windows: physical disk number (str); Linux: /dev/sdX
  size_bytes whole-disk size
  model, serial, wwn   as the OS reports them ("" if not exposed)
  signature  MBR disk signature / GPT disk GUID / lsblk PTUUID ("" if none)
  bus        "USB", "NVMe", "SATA", ... ("" if unknown)
  src        Windows: "native" (IOCTLs) | "wmi" (PowerShell) - which reader
  is_boot / is_system  Windows only, True/False/None; not compared, used for
             the protection check

Pure comparison logic lives in fingerprint_mismatch() so it can be unit tested
without any hardware.
"""

from __future__ import annotations
from .errlog import ignored

import json
import os
import queue
import re
import shlex
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import drives, protect, winnative

IS_WINDOWS = drives.IS_WINDOWS

EXTERNAL_BUSES = frozenset({"USB", "SD", "MMC", "1394"})


# ── Bus / transport (bus-aware confirm) ──────────────────────────────────

def identity_bus(identity: Optional[dict]) -> str:
    """Best available transport name for a Windows disk identity. MSFT_Disk's
    BusType is authoritative (a USB SSD in UASP mode has InterfaceType "SCSI"
    but BusType "USB"); InterfaceType == "USB" is the fallback."""
    if not identity:
        return ""
    bus = (identity.get("bus") or "").strip()
    if bus:
        return bus
    if (identity.get("interface") or "").strip().upper() == "USB":
        return "USB"
    return ""


def identity_is_usb(identity: Optional[dict]) -> bool:
    return identity_bus(identity).upper() == "USB"


def identity_transport_note(identity: Optional[dict]) -> str:
    """Text for the confirm dialog about how the disk is attached ("" = nothing
    to say). A loud warning only for a bus that is positively NOT external; a
    disk whose bus can't be determined gets a mild note instead, so legitimate
    USB drives are not cried wolf over (which trains people to click through)."""
    if not identity:
        return ""
    bus = identity_bus(identity)
    if bus:
        if bus.upper() in EXTERNAL_BUSES:
            return ""
        return (f"⚠ This disk is attached as {bus}, not USB - double-check "
                "this isn't an internal or system drive.")
    iface = (identity.get("interface") or "").strip()
    if iface:
        return (f"Note: Windows reports this disk's interface as \"{iface}\", so UUI-Python "
                "couldn't confirm it is on a USB port. USB drives in UASP mode show "
                "up this way, but double-check it isn't an internal drive.")
    return ""


# ── Comparison ───────────────────────────────────────────────────────────

def _norm(v) -> str:
    return re.sub(r"\s+", "", str(v or "")).lower()


def _norm_text(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip().lower()


def fingerprint_mismatch(expected: Optional[dict], live: Optional[dict]) -> str:
    """"" if `live` is still the disk described by `expected`, else a short
    human reason. Fail-closed: a field known at confirmation that is blank or
    different now is a mismatch."""
    if not expected:
        return "UUI-Python has no record of which drive you confirmed"
    if not live:
        return "the drive could not be read again"
    ed, ld = str(expected.get("disk") or ""), str(live.get("disk") or "")
    if ed and ld and ed != ld:
        return f"it is now {ld}, but {ed} was the drive you confirmed"
    es, ls = int(expected.get("size_bytes") or 0), int(live.get("size_bytes") or 0)
    if es:
        if not ls:
            return "its size can no longer be read"
        if abs(es - ls) > max(16 * 1024 * 1024, es // 200):
            return (f"its size changed ({ls / 1e9:.1f} GB now, "
                    f"{es / 1e9:.1f} GB when you confirmed it)")
    # Two different readers (native IOCTLs vs PowerShell/WMI) format serial and
    # model differently, so when the source differs only the source-independent
    # fields (disk, size, signature, bus) are compared.
    same_src = (expected.get("src") or "") == (live.get("src") or "")
    for key, what in (("serial", "serial number"), ("wwn", "WWN"),
                      ("signature", "disk signature")):
        if key == "serial" and not same_src:
            continue
        ev = _norm(expected.get(key))
        if not ev:
            continue
        lv = _norm(live.get(key))
        if not lv:
            return f"its {what} can no longer be read"
        if ev != lv:
            return f"its {what} no longer matches the drive you confirmed"
    em, lm = _norm_text(expected.get("model")), _norm_text(live.get("model"))
    if same_src:
        if em and not lm:
            return "its model name can no longer be read"
        if em and lm and em != lm:
            return "its model name changed"
        ep, lp = expected.get("partitions"), live.get("partitions")
        if isinstance(ep, int) and isinstance(lp, int) and ep != lp:
            return f"its partition count changed ({lp} now, {ep} when you confirmed it)"
    eb, lb = _norm(expected.get("bus")), _norm(live.get("bus"))
    if eb and lb and eb != lb:
        return "its connection type changed"
    return ""


def verify_fingerprint(expected: Optional[dict], fetch: Callable[[], Optional[dict]],
                       attempts: int = 2, delay: float = 1.0
                       ) -> Tuple[bool, str, Optional[dict]]:
    """Fetch the live fingerprint and compare. One short retry absorbs a
    transient blank read (WMI/udev hiccup) without ever letting a real
    mismatch through. Returns (ok, reason, live)."""
    reason, live = "", None
    for i in range(max(1, attempts)):
        try:
            live = fetch()
        except Exception:
            live = None
        reason = fingerprint_mismatch(expected, live)
        if not reason:
            return True, "", live
        if i < attempts - 1:
            time.sleep(delay)
    return False, reason, live


# ── Windows fingerprints ─────────────────────────────────────────────────

def fingerprint_from_identity(identity: dict, disk) -> dict:
    return {
        "platform": "windows",
        "disk": str(disk),
        "size_bytes": int(identity.get("size_bytes") or 0),
        "model": identity.get("model") or "",
        "serial": identity.get("serial") or "",
        "wwn": "",
        "signature": identity.get("signature") or "",
        "bus": identity_bus(identity),
        "partitions": identity.get("partitions"),
        "src": identity.get("src") or "",
        "is_boot": identity.get("is_boot"),
        "is_system": identity.get("is_system"),
    }


def windows_fingerprint(disk_num=None, letter: str = "") -> Optional[dict]:
    """Live fingerprint of a physical disk by number, or of the disk behind a
    drive letter. None if it can't be read right now."""
    if disk_num not in (None, ""):
        try:
            num = int(disk_num)
        except (TypeError, ValueError):
            return None
        ident = drives._windows_disk_identity_by_index(num)
    elif letter:
        num, ident = drives._windows_disk_identity_by_letter(letter)
    else:
        return None
    if ident is None or num in (None, ""):
        return None
    return fingerprint_from_identity(ident, num)


# ── Linux fingerprints (lsblk, no extra dependencies) ────────────────────

_LSBLK_FP_COLS = (
    "NAME,TYPE,PKNAME,SIZE,MODEL,SERIAL,WWN,PTUUID,TRAN,RM",
    "NAME,TYPE,PKNAME,SIZE,MODEL,SERIAL,TRAN,RM",
    "NAME,TYPE,SIZE,MODEL,SERIAL",
)


def _fp_from_lsblk_row(row: dict) -> dict:
    def _s(k):
        return str(row.get(k) or "").strip()
    try:
        size = int(_s("size") or 0)
    except ValueError:
        size = 0
    return {
        "platform": "linux",
        "disk": _s("name"),
        "size_bytes": size,
        "model": _s("model"),
        "serial": _s("serial"),
        "wwn": _s("wwn"),
        "signature": _s("ptuuid"),
        "bus": _s("tran").upper(),
    }


def _linux_lsblk_rows(devices: Optional[List[str]] = None) -> List[dict]:
    """Top-level lsblk rows (whole devices), trying progressively smaller
    column sets so an old util-linux that lacks WWN/PTUUID still works."""
    for cols in _LSBLK_FP_COLS:
        try:
            out = drives._check_output(["lsblk", "-dJbp", "-o", cols] + list(devices or []),
                                       text=True, timeout=6, stderr=subprocess.DEVNULL)
            return json.loads(out).get("blockdevices", []) or []
        except Exception:
            continue
    return []


def linux_fingerprints_all() -> Dict[str, dict]:
    """device path -> fingerprint for every whole disk, in ONE lsblk call."""
    res: Dict[str, dict] = {}
    for row in _linux_lsblk_rows():
        if str(row.get("type") or "") == "disk" and row.get("name"):
            fp = _fp_from_lsblk_row(row)
            res[fp["disk"]] = fp
    return res


def capture_fingerprint_linux(device: str) -> Optional[dict]:
    """Live fingerprint of the whole disk behind `device` (a partition is
    resolved to its parent disk)."""
    rows = _linux_lsblk_rows([device])
    if not rows:
        return None
    row = rows[0]
    if str(row.get("type") or "") == "part" and row.get("pkname"):
        rows = _linux_lsblk_rows([str(row["pkname"])])
        if not rows:
            return None
        row = rows[0]
    fp = _fp_from_lsblk_row(row)
    return fp if fp["disk"] else None


def annotate_fingerprints_linux(drive_list: List[dict]) -> None:
    """Attach the scan-time fingerprint to each Linux drive dict as d["fp"], so
    whatever the user selects carries the identity they were shown."""
    if IS_WINDOWS:
        return
    fps = linux_fingerprints_all()
    for d in drive_list:
        if "error" in d:
            continue
        fp = fps.get(d.get("device") or "")
        if fp:
            d["fp"] = fp


def annotate_fingerprints_windows(drive_list: List[dict]) -> None:
    """Windows counterpart of annotate_fingerprints_linux(): d["fp"] is the
    scan-time fingerprint of the physical disk behind each listed drive, read
    natively (no PowerShell; a disk that can't be read that way just gets no
    "fp", and the GUI captures one live instead). It is what non-erasing
    writes (adding/removing ISOs, queues) check against."""
    if not IS_WINDOWS:
        return
    cache: Dict[str, Optional[dict]] = {}
    for d in drive_list:
        if "error" in d:
            continue
        num = d.get("phys_drive") if isinstance(d.get("phys_drive"), int) else d.get("disk_num")
        if num in (None, "") or not str(num).isdigit():
            continue
        key = str(num)
        if key not in cache:
            try:
                ident = winnative.identity_native(int(key))
            except Exception:
                ident = None
            cache[key] = fingerprint_from_identity(ident, key) if ident else None
        if cache[key]:
            d["fp"] = cache[key]


# ── Linux same-disk pin (inside the root script) ─────────────────────────

def linux_identity_guard_snippet(device: str, fp: Optional[dict]) -> str:
    """Shell lines for the ROOT script, placed right after fail() is defined:
    re-checks size/serial/WWN/disk signature of the device right before
    anything is written. The Python-side check runs BEFORE the pkexec/sudo
    prompt; this one runs after it, so a replug while the password dialog was
    open is still caught."""
    if not fp or not device:
        return ""
    qdev = shlex.quote(device)
    lines = [f"_GDEV={qdev}"]
    size = int(fp.get("size_bytes") or 0)
    if size:
        lines.append(
            f'[ "$(blockdev --getsize64 "$_GDEV" 2>/dev/null || echo 0)" = "{size}" ] || '
            'fail "$_GDEV is no longer the same size as the drive you confirmed - '
            'the device name may have changed. Nothing was changed."')
    for key, col, what in (("serial", "SERIAL", "serial number"), ("wwn", "WWN", "WWN"),
                           ("signature", "PTUUID", "disk signature")):
        v = re.sub(r"\s+", "", str(fp.get(key) or ""))
        if v:
            lines.append(
                f'[ "$(lsblk -dno {col} "$_GDEV" 2>/dev/null | head -n1 | tr -d "[:space:]")" = '
                f'{shlex.quote(v)} ] || fail "$_GDEV: the {what} no longer matches the drive you '
                'confirmed - the device name may have changed. Nothing was changed."')
    return "\n".join(lines)


def inject_linux_guard(script: str, device: str, fp: Optional[dict]) -> str:
    """Insert the identity guard into a root script after its fail() helper
    (or, if it has none, after the first `set -...` line with one added)."""
    guard = linux_identity_guard_snippet(device, fp)
    if not guard:
        return script
    lines = script.split("\n")
    for i, ln in enumerate(lines):
        if ln.startswith("fail()"):
            return "\n".join(lines[:i + 1] + [guard] + lines[i + 1:])
    for i, ln in enumerate(lines):
        if ln.startswith("set -"):
            return "\n".join(lines[:i + 1]
                             + ['fail() { echo "ERROR: $*" >&2; exit 1; }', guard]
                             + lines[i + 1:])
    return 'fail() { echo "ERROR: $*" >&2; exit 1; }\n' + guard + "\n" + script


# ── Partition layout + update layout check ───────────────────────────────

def windows_partition_layout(disk_num) -> Optional[List[Tuple[int, int]]]:
    return winnative.partition_layout(disk_num)


def linux_partition_layout(device: str, sysfs: str = "/sys/class/block"
                           ) -> Optional[List[Tuple[int, int]]]:
    """Sorted (start_sector, size_sectors) of every partition of a whole disk,
    from sysfs (no root, no extra tools). None if it can't be read."""
    name = os.path.basename(str(device))
    base = os.path.join(sysfs, name)
    if not name or not os.path.isdir(base):
        return None
    parts: List[Tuple[int, int]] = []
    try:
        for entry in os.listdir(base):
            pdir = os.path.join(base, entry)
            if entry.startswith(name) and os.path.exists(os.path.join(pdir, "partition")):
                with open(os.path.join(pdir, "start")) as f:
                    start = int(f.read().strip())
                with open(os.path.join(pdir, "size")) as f:
                    size = int(f.read().strip())
                parts.append((start, size))
    except (OSError, ValueError):
        return None
    return sorted(parts)


def layout_changed(before: Optional[list], after: Optional[list]) -> str:
    """"" if the two partition layouts are identical (or either is unknown),
    else a short description of the difference."""
    if before is None or after is None:
        return ""
    b = [tuple(x) for x in before]
    a = [tuple(x) for x in after]
    if b == a:
        return ""
    if len(b) != len(a):
        return f"{len(b)} partition(s) before, {len(a)} after"
    return "a partition's position or size changed"


def update_layout_verdict(before: Optional[list], after: Optional[list]) -> Tuple[str, str]:
    """(log_type, message) after an UPDATE: "" = fine, "warn" = couldn't
    check, "error" = the update changed the partition layout (it never should)."""
    if before is None:
        return "", ""
    if after is None:
        return "warn", ("Couldn't re-read the partition table afterwards to double-check "
                        "that the update left it unchanged.")
    why = layout_changed(before, after)
    if why:
        return "error", (f"The partition layout changed during an update ({why}). An update "
                         "should never do this - stop and check this drive before writing "
                         "anything else to it.")
    return "", ""


# ── Protection (system disk / running-from disk / marker file) ───────────

def windows_letters_on_disk(disk_num) -> List[str]:
    """Drive letters whose volume lives on physical disk `disk_num` - pure
    ctypes (no PowerShell)."""
    letters: List[str] = []
    if not IS_WINDOWS:
        return letters
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        return letters
    for i in range(26):
        if mask & (1 << i):
            ch = chr(ord("A") + i)
            try:
                if winnative.letter_disk_num(f"{ch}:") == str(disk_num):
                    letters.append(f"{ch}:")
            except Exception:
                ignored()
    return letters


def windows_protected_disks_strict() -> Optional[Set[str]]:
    """Disks Windows boots from or UUI-Python runs from, or None if that can't
    be determined (unlike drives._windows_protected_disk_nums(), which
    silently returns an empty set on failure - fine for hiding drives from a
    list, not for deciding whether to erase one)."""
    letters = {os.environ.get("SystemDrive", "C:")[:1].upper()}
    try:
        sd = str(drives.BASE_DIR.resolve())
        if len(sd) >= 2 and sd[1] == ":" and sd[0].isalpha():
            letters.add(sd[0].upper())
    except Exception:
        ignored()
    found: Set[str] = set()
    for ch in letters:
        num = winnative.letter_disk_num(f"{ch}:")
        if not num:
            return None
        found.add(str(num))
    found |= {str(x) for x in (drives._windows_protected_disk_nums_cache or ())}
    return found


def target_protection_windows(disk_num, live_fp: Optional[dict], erase: bool) -> str:
    """"" if allowed, else "running" | "unknown" | "marker"."""
    live_fp = live_fp or {}
    strict = windows_protected_disks_strict()
    if strict is not None and str(disk_num) in strict:
        return "running"
    if live_fp.get("is_boot") or live_fp.get("is_system"):
        return "running"
    if (strict is None and live_fp.get("is_boot") is None
            and live_fp.get("is_system") is None):
        return "unknown"
    if erase:
        for letter in windows_letters_on_disk(disk_num):
            if protect.has_lock_marker(letter + "\\"):
                return "marker"
    return ""


def _linux_mountpoints(device: str) -> List[str]:
    try:
        out = drives._check_output(["lsblk", "-nrpo", "MOUNTPOINT", device], text=True,
                                   timeout=5, stderr=subprocess.DEVNULL)
    except Exception:
        return []
    return [ln.strip() for ln in out.splitlines() if ln.strip().startswith("/")]


def target_protection_linux(device: str, erase: bool) -> str:
    if protect.device_is_boot_backing(device):
        return "running"
    if erase:
        for mnt in _linux_mountpoints(device):
            if protect.has_lock_marker(mnt):
                return "marker"
    return ""


PROTECTION_TEXT = {
    "running": "This is the drive Windows or UUI-Python is running from, so UUI-Python won't touch it.",
    "unknown": ("UUI-Python couldn't confirm that this isn't the drive the system is running "
                "from, so it won't touch it."),
    "marker": ("This drive has a UUIDRV, YUMIDRV or APPND file in its root, which protects it "
               "from being erased. Delete that file if you really want to erase the drive."),
}


# ── The gate ─────────────────────────────────────────────────────────────

def check_target(expected: Optional[dict], *, device: str = "", disk_num=None,
                 letter: str = "", erase: bool = True
                 ) -> Tuple[bool, str, Optional[dict]]:
    """The single pre-write gate: is this still the confirmed disk AND is it
    allowed to be changed? Returns (ok, reason, live_fingerprint)."""
    if not expected:
        return False, ("UUI-Python has no record of which drive you confirmed, so it won't "
                       "write to it. Refresh the drive list and try again."), None
    if IS_WINDOWS:
        if disk_num in (None, "") and not letter:
            return False, "Couldn't tell which physical disk this is. Nothing was changed.", None
        ok, why, live = verify_fingerprint(
            expected, lambda: windows_fingerprint(disk_num=disk_num, letter=letter))
        shown = f"Disk {disk_num}" if disk_num not in (None, "") else letter
    else:
        if not device:
            return False, "Couldn't tell which drive this is. Nothing was changed.", None
        ok, why, live = verify_fingerprint(
            expected, lambda: capture_fingerprint_linux(device))
        shown = device
    if not ok:
        return False, (f"{shown} is no longer the drive you confirmed: {why}. The drive "
                       "may have been unplugged and replugged. Nothing was changed - "
                       "refresh the drive list and try again."), live
    if IS_WINDOWS:
        prot = target_protection_windows(live.get("disk"), live, erase)
    else:
        prot = target_protection_linux(device, erase)
    if prot:
        return False, PROTECTION_TEXT.get(prot, "This drive is protected."), live
    return True, "", live


def guard_job_target(body: dict, q: "queue.Queue", *, key: str = "fingerprint",
                     device: str = "", disk_num=None, letter: str = "",
                     erase: bool = True) -> Optional[dict]:
    """Worker-side wrapper: runs check_target() against body[key]. On failure
    it reports the error, finishes the job (rc=1) and returns None; the caller
    must simply `return`. On success returns the live fingerprint."""
    ok, reason, live = check_target(body.get(key), device=device, disk_num=disk_num,
                                    letter=letter, erase=erase)
    if not ok:
        q.put({"type": "error", "text": reason})
        q.put({"type": "done", "rc": 1})
        return None
    return live


def _linux_source_device(root: str) -> str:
    """/dev/... block device holding the filesystem at `root`. The st_dev of a
    FUSE mount (exfat-fuse, ntfs-3g) is not a block device, so fall back to the
    mount table's source for the mount that contains `root`."""
    name = protect._dev_name_of_path(root)
    if name and os.path.isdir(os.path.join("/sys/class/block", name)):
        return "/dev/" + name
    try:
        real = os.path.realpath(root)
        best = None
        for m in protect._read_mountinfo():
            mnt = m.get("mnt") or ""
            if real == mnt or real.startswith(mnt.rstrip("/") + "/"):
                if best is None or len(mnt) > len(best.get("mnt") or ""):
                    best = m
        if best and str(best.get("source") or "").startswith("/dev/"):
            return os.path.realpath(best["source"])
    except Exception:
        ignored()
    return ""


def check_same_drive(expected: Optional[dict], root: str) -> Tuple[bool, str]:
    """Gate for the writes that don't erase anything (adding, downloading and
    removing ISOs, queue items): is the filesystem at `root` (a drive letter
    on Windows, a mount point on Linux) still on the disk the user picked?
    Catches a drive swapped at the same letter/mount point, and one that was
    reformatted or prepared again (disk signature / PTUUID / partition count
    change). No protection test: these writes are allowed on a protected
    drive. Returns (ok, reason)."""
    root = str(root or "")
    if not expected:
        return False, ("UUI-Python has no record of which drive you picked, so it won't "
                       "write to it. Refresh the drive list, pick the drive and try again.")
    if IS_WINDOWS:
        letter = root.rstrip("\\/")[:2].upper()
        if not re.fullmatch(r"[A-Z]:", letter):
            return False, f"Couldn't tell which drive {root} is. Nothing was written."
        shown = letter
        fetch = lambda: windows_fingerprint(letter=letter)      # noqa: E731
    else:
        src = _linux_source_device(root)
        if not src:
            return False, f"Couldn't tell which device {root} is on. Nothing was written."
        shown = root
        fetch = lambda: capture_fingerprint_linux(src)  # noqa: E731
    ok, why, _live = verify_fingerprint(expected, fetch)
    if not ok:
        return False, (f"{shown} is no longer the drive you picked: {why}. It may have been "
                       "swapped, reformatted or prepared again. Stopped before writing - "
                       "refresh the drive list, pick the drive and try again.")
    return True, ""


def same_drive_or_stop(body: dict, root, q: "queue.Queue", *, key: str = "fingerprint") -> bool:
    """Worker-side wrapper for check_same_drive(): on failure reports the
    error, finishes the job (rc=1) and returns False."""
    ok, reason = check_same_drive(body.get(key), str(root))
    if not ok:
        q.put({"type": "error", "text": reason})
        q.put({"type": "done", "rc": 1})
    return ok


def describe_target(fp: Optional[dict]) -> str:
    """One-line description for the log / bug reports (no serial numbers)."""
    if not fp:
        return "unknown drive"
    where = (f"Disk {fp.get('disk')}" if fp.get("platform") == "windows"
             else str(fp.get("disk") or "?"))
    gb = (fp.get("size_bytes") or 0) / 1024 ** 3
    bits = [where]
    if fp.get("model"):
        bits.append(f"\"{fp['model']}\"")
    if gb:
        bits.append(f"{gb:.1f} GB")
    if fp.get("bus"):
        bits.append(f"bus {fp['bus']}")
    return ", ".join(bits)
