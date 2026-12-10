"""
uui_engine/oscheck.py - "what is already on this drive?" before it is erased.

Before Prepare or Wipe Disk erases a drive, UUI-Python says when the drive
appears to hold an installed operating system (Windows, macOS, Linux - by name
where it can be read, e.g. "Ubuntu 24.04"), encrypted BitLocker / LUKS
partitions, or a disk image written to it (a live USB). The point is to catch
"wrong drive" before it happens, so the wording says what was seen and how
sure it is; nothing here ever blocks an erase on its own.

Evidence, strongest first:
  * files on a readable partition: Windows\\System32 (+ ntoskrnl.exe's version
    for the name), etc/os-release, System/Library/CoreServices/SystemVersion.plist
  * partition type: Windows recovery, Apple APFS / HFS+, Linux root / swap / LVM /
    LUKS (GPT GUIDs, MBR ids)
  * on-disk signatures in the first 128 KiB of each partition (BitLocker, LUKS,
    NTFS, ext2/3/4, btrfs, XFS, APFS, HFS+, swap) - read straight from the disk
    on Windows (Administrator, which the build runs as), from lsblk/udev on Linux.

Nothing is mounted to look: unmounted Linux partitions are judged by type and
signature only. Every function is best-effort and never raises; a disk that
can't be read just reports nothing.

On Windows, inspect_disk_windows(disk_num); on Linux, inspect_disk_linux(device).
Both return a list of findings: {"kind", "text", "strong"} where kind is
windows | macos | linux | bitlocker | luks | image, and strong=True means the
confirmation should make the user type ERASE.
"""

from __future__ import annotations
from .errlog import ignored

import json
import os
import plistlib
import re
import struct
import subprocess
import sys
from typing import Dict, List, Optional

IS_WINDOWS = sys.platform.startswith("win")

HEAD_BYTES = 128 * 1024
MIB = 1024 * 1024

# ── Partition types ──────────────────────────────────────────────────────

GPT_TYPES = {
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "win_recovery",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae": "win_msr",
    "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "basic_data",
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "esp",
    "7c3457ef-0000-11aa-aa11-00306543ecac": "apple_apfs",
    "48465300-0000-11aa-aa11-00306543ecac": "apple_hfs",
    "426f6f74-0000-11aa-aa11-00306543ecac": "apple_boot",
    "52637672-7900-11aa-aa11-00306543ecac": "apple_boot",   # Apple recovery HD
    "4f68bce3-e8cd-4db1-96e7-fbcaf984b709": "linux_root",   # x86-64
    "44479540-f297-41b2-9af7-d131d5f0458a": "linux_root",   # x86
    "b921b045-1df0-41c3-af44-4c6f280d3fae": "linux_root",   # arm64
    "69dad710-2ce4-4e3c-b16c-21a1d49abed3": "linux_root",   # arm32
    "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f": "linux_swap",
    "e6d6d379-f507-44c2-a23c-238f2a3df928": "linux_lvm",
    "ca7d7ccb-63ed-4c53-861c-1742536059cc": "linux_luks",
    "933ac7e1-2eb4-4f13-b844-0e14e2aef915": "linux_home",
    "0fc63daf-8483-4772-8e79-3d69d8477de4": "linux_fs",
    "bc13c2ff-59e6-4262-a352-b275fd6f7172": "linux_boot",   # XBOOTLDR
}
MBR_TYPES = {
    0x27: "win_recovery", 0x07: "ntfs_or_exfat", 0x82: "linux_swap", 0x83: "linux_fs",
    0x8E: "linux_lvm", 0xAF: "apple_hfs", 0xEF: "esp", 0xA8: "apple_boot",
}


def part_role(ptype) -> str:
    """Role name for a GPT type GUID / MBR type id (any common spelling), or ""."""
    if ptype is None:
        return ""
    if isinstance(ptype, int):
        return MBR_TYPES.get(ptype, "")
    t = str(ptype).strip().strip("{}").lower()
    if not t:
        return ""
    if t in GPT_TYPES:
        return GPT_TYPES[t]
    m = re.fullmatch(r"(?:0x)?([0-9a-f]{1,2})", t)
    if m:
        return MBR_TYPES.get(int(m.group(1), 16), "")
    return ""


# ── On-disk signatures (pure, testable) ──────────────────────────────────

def scan_signature(head: bytes) -> str:
    """Filesystem / container in the first bytes of a partition, from its own
    magic numbers: bitlocker, luks, ntfs, exfat, fat, ext, btrfs, xfs, apfs,
    hfsplus, swap, iso9660 - or "" if none is recognised."""
    h = head or b""
    if h[3:11] == b"-FVE-FS-":
        return "bitlocker"
    if h[:6] == b"LUKS\xba\xbe" or h[:6] == b"SKUL\xba\xbe":
        return "luks"
    if h[3:11] == b"NTFS    ":
        return "ntfs"
    if h[3:11] == b"EXFAT   ":
        return "exfat"
    if h[:4] == b"XFSB":
        return "xfs"
    if h[32:36] == b"NXSB":
        return "apfs"
    if len(h) >= 1026 and h[1024:1026] in (b"H+", b"HX"):
        return "hfsplus"
    if len(h) >= 1024 + 0x3A and struct.unpack_from("<H", h, 1024 + 0x38)[0] == 0xEF53:
        return "ext"
    if len(h) >= 65536 + 72 and h[65536 + 64:65536 + 72] == b"_BHRfS_M":
        return "btrfs"
    if len(h) >= 4096 and h[4086:4096] in (b"SWAPSPACE2", b"SWAP-SPACE"):
        return "swap"
    if len(h) >= 0x8006 and h[0x8001:0x8006] == b"CD001":
        return "iso9660"
    if h[82:87] == b"FAT32" or h[54:57] == b"FAT":
        return "fat"
    return ""


def fat_label(head: bytes) -> str:
    """Volume label from a FAT12/16/32 boot sector ("" if none)."""
    try:
        raw = head[71:82] if head[82:87] == b"FAT32" else head[43:54]
        lbl = raw.replace(b"\0", b" ").decode("ascii", "replace").strip()
        if not lbl or not lbl.isprintable() or lbl.upper() == "NO NAME":
            return ""
        return lbl
    except Exception:
        return ""


def ext_label(head: bytes) -> str:
    try:
        return head[1024 + 0x78:1024 + 0x88].split(b"\0")[0].decode("utf-8", "replace").strip()
    except Exception:
        return ""


# ── Names from files on a readable partition ─────────────────────────────

def _child_ci(parent: str, name: str) -> Optional[str]:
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


def _path_ci(root: str, *parts: str) -> Optional[str]:
    cur = root
    for p in parts:
        cur = _child_ci(cur, p) if cur else None
        if not cur:
            return None
    return cur


def windows_name_from_version(major: int, minor: int, build: int) -> str:
    if major == 10:
        return "Windows 11" if build >= 22000 else "Windows 10"
    return {(6, 3): "Windows 8.1", (6, 2): "Windows 8", (6, 1): "Windows 7",
            (6, 0): "Windows Vista", (5, 1): "Windows XP", (5, 2): "Windows XP"}.get(
        (major, minor), "Windows")


def pe_file_version(path: str, max_read: int = 64 * MIB) -> Optional[tuple]:
    """(major, minor, build) from a PE file's VS_FIXEDFILEINFO, found by its
    signature - no Windows API, so it also works on Linux. The version resource
    sits near the end of ntoskrnl.exe, so the tail is searched first."""
    sig = struct.pack("<I", 0xFEEF04BD)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            for start in (max(0, size - 4 * MIB), 0):
                f.seek(start)
                data = f.read(min(max_read, size - start))
                i = data.find(sig)
                while i >= 0 and i + 16 <= len(data):
                    struc, ms, ls = struct.unpack_from("<III", data, i + 4)
                    if struc in (0x00010000, 0):
                        return (ms >> 16, ms & 0xFFFF, ls >> 16)
                    i = data.find(sig, i + 4)
                if start == 0:
                    break
    except OSError:
        ignored()
    return None


def windows_name_at(root: str) -> str:
    """"Windows 11" etc. if `root` holds an installed Windows, "Windows" if it
    does but the version can't be read, "" if not."""
    sys32 = _path_ci(root, "Windows", "System32")
    if not sys32 or not os.path.isdir(sys32):
        return ""
    names = set()
    try:
        with os.scandir(sys32) as it:
            names = {e.name.lower() for e in it}
    except OSError:
        return "Windows"
    if not names & {"ntoskrnl.exe", "winload.exe", "winload.efi", "config"}:
        return ""
    kern = _child_ci(sys32, "ntoskrnl.exe")
    ver = pe_file_version(kern) if kern else None
    return windows_name_from_version(*ver) if ver else "Windows"


def parse_os_release(text: str) -> str:
    vals: Dict[str, str] = {}
    for ln in (text or "").splitlines():
        m = re.match(r'\s*([A-Z_]+)\s*=\s*(.*)\s*$', ln)
        if m:
            vals[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    if vals.get("PRETTY_NAME"):
        return vals["PRETTY_NAME"]
    name = vals.get("NAME", "")
    ver = vals.get("VERSION_ID") or vals.get("VERSION", "")
    return f"{name} {ver}".strip()


def linux_name_at(root: str) -> str:
    for parts in (("etc", "os-release"), ("usr", "lib", "os-release")):
        p = _path_ci(root, *parts)
        if p and os.path.isfile(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    name = parse_os_release(f.read(16384))
                if name:
                    return name
            except OSError:
                ignored()
    return ""


def macos_name_at(root: str) -> str:
    p = _path_ci(root, "System", "Library", "CoreServices", "SystemVersion.plist")
    if not p:
        return ""
    try:
        with open(p, "rb") as f:
            d = plistlib.load(f)
        return f"{d.get('ProductName') or 'macOS'} {d.get('ProductVersion') or ''}".strip()
    except Exception:
        return "macOS"


# ── Turning partitions into findings ─────────────────────────────────────

LINUX_FS = {"ext", "ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "jfs", "reiserfs"}
OWN_OS_LABEL = "PLX-ROOT"       # the partition UUI's own OS Image tab creates


_FS_SHOWN = {"ntfs": "NTFS", "exfat": "exFAT", "fat": "FAT", "vfat": "FAT", "ext": "ext4",
             "btrfs": "Btrfs", "xfs": "XFS", "apfs": "APFS", "hfsplus": "HFS+", "swap": "swap",
             "luks": "LUKS", "bitlocker": "BitLocker", "iso9660": "ISO 9660", "f2fs": "F2FS",
             "lvm2_member": "LVM", "udf": "UDF"}


def _size_txt(n) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    return f"{max(1, round(n / 1024 ** 2))} MB"


def _describe_part(p: dict) -> str:
    """'ext4, 8.0 GB' / 'Ventoy boot partition, 32 MB' / 'no recognised file system, 2.0 GB'."""
    label = (p.get("label") or "").strip()
    fs = (p.get("fs") or "").lower()
    if label.upper() == "VTOYEFI":
        kind = "Ventoy boot partition"
    elif p.get("role") == "esp":
        kind = "EFI system partition"
    elif p.get("role") == "win_recovery":
        kind = "Windows recovery"
    elif fs:
        kind = _FS_SHOWN.get(fs, fs)
    else:
        kind = "no recognised file system"
    if label and label.upper() != "VTOYEFI":
        kind += f" \"{label}\""
    size = _size_txt(p.get("size"))
    return f"{kind}, {size}" if size else kind


def other_partitions(parts: List[dict]) -> List[dict]:
    """Partitions on the disk besides the one UUI looked inside (the drive's
    letter / mount point, marked "selected"). Prepare and Wipe erase the whole
    disk, and these may hold files UUI can't see. The Microsoft reserved
    partition (a 16 MB placeholder with no files) is left out. With no partition
    marked, a single partition is taken to be the main one."""
    real = [p for p in parts if p.get("role") != "win_msr" and not p.get("is_disk")]
    if not any(p.get("selected") for p in real):
        return [] if len(real) <= 1 else real
    return [p for p in real if not p.get("selected")]


def conclude(parts: List[dict], disk_head_fs: str = "") -> List[dict]:
    """parts: [{"role", "fs", "label", "where", "size", "selected", "names":
    {"windows","linux","macos"}}] (all optional). Returns the findings list
    described in the module docstring."""
    out: List[dict] = []

    def add(kind, text, strong=True):
        if not any(f["text"] == text for f in out):
            out.append({"kind": kind, "text": text, "strong": strong})

    roles = {p.get("role") for p in parts}
    fss = {(p.get("fs") or "").lower() for p in parts}

    # Windows
    win_named = [p for p in parts if (p.get("names") or {}).get("windows")]
    for p in win_named:
        where = f" (on {p['where']})" if p.get("where") else ""
        add("windows", f"{p['names']['windows']}{where}")
    if not win_named and "win_recovery" in roles:
        add("windows", "Windows (it has a Windows recovery partition)")

    # macOS
    mac_named = [p for p in parts if (p.get("names") or {}).get("macos")]
    for p in mac_named:
        add("macos", p["names"]["macos"])
    if not mac_named:
        if "apfs" in fss or "apple_apfs" in roles:
            add("macos", "macOS or Mac data (an APFS partition)")
        elif "hfsplus" in fss or "apple_hfs" in roles or "apple_boot" in roles:
            add("macos", "macOS or Mac data (an HFS+ partition)")

    # Linux
    lin_named = [p for p in parts if (p.get("names") or {}).get("linux")]
    for p in lin_named:
        where = f" (on {p['where']})" if p.get("where") else ""
        add("linux", f"{p['names']['linux']}{where}")
    own = [p for p in parts if (p.get("label") or "").upper() == OWN_OS_LABEL]
    if own and not lin_named:
        # UUI's own OS image: said, but not a reason to type ERASE - that would make
        # every wipe of your own UUI drive ask for it, and teach people to type it
        # without reading.
        add("linux", "the PendriveLinux OS (installed by UUI's OS Image tab)", strong=False)
    linux_parts = [p for p in parts if (p.get("fs") or "").lower() in LINUX_FS
                   and (p.get("label") or "").upper() != OWN_OS_LABEL]
    if not lin_named and not own:
        shown = {"ext": "ext2/3/4"}
        kinds = sorted({shown.get((p.get("fs") or "").lower(), (p.get("fs") or "").lower())
                        for p in linux_parts})
        installed_hint = ("linux_root" in roles or "linux_swap" in roles or "swap" in fss
                          or "linux_lvm" in roles or "lvm2_member" in fss)
        if linux_parts and installed_hint:
            add("linux", f"Linux ({', '.join(kinds)} with swap/LVM/root partitions)")
        elif "linux_root" in roles:
            add("linux", "Linux (it has a Linux root partition)")
        # (A Linux-formatted data partition on its own is not an installed OS; other
        # partitions are listed with their file system below.)

    # Encryption
    n_bl = sum(1 for p in parts if (p.get("fs") or "").lower() == "bitlocker")
    if n_bl:
        add("bitlocker", "BitLocker-encrypted " + ("partitions" if n_bl > 1 else "partition")
            + " (UUI can't see inside)")
    n_lk = sum(1 for p in parts if (p.get("fs") or "").lower() in ("luks", "crypto_luks")
               or p.get("role") == "linux_luks")
    if n_lk:
        add("luks", "LUKS-encrypted " + ("partitions" if n_lk > 1 else "partition")
            + " (UUI can't see inside)")

    # A disk image written straight to the drive (a live USB made with dd / Rufus DD mode)
    is_image = disk_head_fs == "iso9660" or "iso9660" in fss
    if is_image:
        add("image", "a disk image written to it (for example a Linux live USB)", strong=False)

    # Other partitions - erased too, and they may hold files UUI can't see. (Not for a
    # written image: its partitions are part of the image.)
    others = [] if is_image else other_partitions(parts)
    if others:
        any_sel = any(p.get("selected") for p in parts)
        shown = "; ".join(_describe_part(p) for p in others[:4])
        more = f"; +{len(others) - 4} more" if len(others) > 4 else ""
        noun = "partition" if len(others) == 1 else "partitions"
        lead = f"{len(others)} other {noun}" if any_sel else f"{len(others)} {noun}"
        detail = f"{lead} ({shown}{more})"
        pron = "it" if len(others) == 1 else "they"
        add("partitions", f"{detail} - {pron} may hold files", strong=False)
        out[-1]["detail"] = detail        # short form, for the Step 2 card's sentence
    return out


def describe(findings: List[dict]) -> str:
    """The text the confirmation windows show, or "" when nothing was found."""
    if not findings:
        return ""
    lines = "\n".join(f"\u2022 {f['text']}" for f in findings)
    tail = ("If you're not sure this is the right drive, cancel and check it first."
            if any(f["strong"] for f in findings) else
            "Make sure you don't need anything on it.")
    return f"This drive appears to contain:\n{lines}\n{tail}"


def needs_typed_confirm(findings: List[dict]) -> bool:
    return any(f.get("strong") for f in findings or [])


# ── Windows host ─────────────────────────────────────────────────────────

def _read_head_windows(disk_num: int, offset: int, length: int = HEAD_BYTES) -> bytes:
    try:
        with open(rf"\\.\PhysicalDrive{int(disk_num)}", "rb", buffering=0) as f:
            f.seek(int(offset))
            return f.read(length)
    except OSError:
        return b""


def inspect_disk_windows(disk_num, *, main_letter: str = "", layout_fn=None, read_fn=None,
                         letters_fn=None, letter_info_fn=None) -> List[dict]:
    """Findings for physical disk `disk_num` (Windows). `main_letter` ("E:") is the
    drive the user picked - its partition is the one UUI looked inside; the others
    are reported. The *_fn hooks are for tests."""
    try:
        from . import guard, osimage_win, winnative
        layout_fn = layout_fn or osimage_win.get_layout
        read_fn = read_fn or _read_head_windows
        letters_fn = letters_fn or guard.windows_letters_on_disk
        letter_info_fn = letter_info_fn or winnative.letter_partition_info
        n = int(disk_num)
        try:
            layout = layout_fn(n)
            plist = layout.get("partitions") or []
        except Exception:
            plist = []
        by_offset: Dict[int, str] = {}
        for letter in letters_fn(n) or []:
            info = letter_info_fn(letter)
            if info and int(info.get("disk", -1)) == n:
                by_offset[int(info["offset"])] = letter
        main = (main_letter or "").strip().rstrip("\\/")[:2].upper()
        parts: List[dict] = []
        for p in plist:
            head = read_fn(n, p["offset"])
            fs = scan_signature(head)
            label = ext_label(head) if fs == "ext" else fat_label(head) if fs == "fat" else ""
            if b"VTOYEFI" in head[:128]:
                label = "VTOYEFI"
            entry = {"role": part_role(p.get("type")), "fs": fs, "label": label,
                     "size": p.get("size", 0), "names": {}}
            letter = by_offset.get(int(p["offset"]))
            if letter and main and letter.upper() == main:
                entry["selected"] = True
            if letter:
                root = letter + "\\"
                entry["where"] = letter
                entry["names"] = {"windows": windows_name_at(root),
                                  "linux": linux_name_at(root),
                                  "macos": macos_name_at(root)}
            parts.append(entry)
        disk_head = scan_signature(read_fn(n, 0))
        return conclude(parts, disk_head)
    except Exception:
        return []


# ── Linux host ───────────────────────────────────────────────────────────

_LSBLK_COLS = "NAME,TYPE,FSTYPE,PARTTYPE,LABEL,MOUNTPOINT,SIZE"


def _lsblk_tree(device: str) -> Optional[dict]:
    for cols in (_LSBLK_COLS, "NAME,TYPE,FSTYPE,LABEL,MOUNTPOINT,SIZE"):
        try:
            out = subprocess.check_output(["lsblk", "-J", "-b", "-p", "-o", cols, device], text=True,
                                          timeout=6, stderr=subprocess.DEVNULL)
            devs = json.loads(out).get("blockdevices") or []
            return devs[0] if devs else None
        except Exception:
            continue
    return None


def _flatten(node: dict) -> List[dict]:
    out = []
    for c in node.get("children") or []:
        out.append(c)
        out.extend(_flatten(c))       # LUKS / LVM children
    return out


_LSBLK_FS = {"crypto_luks": "luks", "bitlocker": "bitlocker", "ext2": "ext", "ext3": "ext",
             "ext4": "ext", "hfsplus": "hfsplus", "hfs": "hfsplus", "apfs": "apfs",
             "swap": "swap", "lvm2_member": "lvm2_member"}


def inspect_disk_linux(device: str, *, main_path: str = "", tree_fn=None) -> List[dict]:
    """Findings for whole disk `device` (/dev/sdX) on Linux, from lsblk/udev plus
    files on any partition that is already mounted. Nothing is mounted.
    `main_path` is where the picked drive is mounted - its partition is the one UUI
    looked inside; the others are reported."""
    try:
        tree = (tree_fn or _lsblk_tree)(device)
        if not tree:
            return []
        parts: List[dict] = []
        main = os.path.realpath(main_path) if main_path else ""
        # A filesystem on the whole disk (no partition table) counts as one partition.
        nodes = _flatten(tree) or ([tree] if (tree.get("fstype") or tree.get("mountpoint")) else [])
        for c in nodes:
            fs = (c.get("fstype") or "").lower()
            fs = _LSBLK_FS.get(fs, fs)
            mnt = (c.get("mountpoint") or "").strip()
            entry = {"role": part_role(c.get("parttype")), "fs": fs,
                     "label": (c.get("label") or "").strip(), "names": {},
                     "size": c.get("size") or 0,
                     # LUKS/LVM children are inside a partition, not partitions of the disk
                     "is_disk": (c.get("type") or "part") not in ("part", "disk")}
            if main and mnt and os.path.realpath(mnt) == main:
                entry["selected"] = True
            if mnt and os.path.isdir(mnt):
                entry["where"] = mnt
                entry["names"] = {"windows": windows_name_at(mnt),
                                  "linux": linux_name_at(mnt),
                                  "macos": macos_name_at(mnt)}
            parts.append(entry)
        disk_fs = (tree.get("fstype") or "").lower()
        return conclude(parts, "iso9660" if disk_fs == "iso9660" else "")
    except Exception:
        return []


def inspect_drive(d: dict) -> List[dict]:
    """Findings for a drive dict from drives.list_drives() (either platform)."""
    try:
        if IS_WINDOWS:
            num = d.get("phys_drive") if isinstance(d.get("phys_drive"), int) else d.get("disk_num")
            if num in (None, "") or not str(num).isdigit():
                return []
            letter = str(d.get("device") or d.get("path") or "")[:2]
            return inspect_disk_windows(int(num), main_letter=letter if letter.endswith(":") else "")
        dev = d.get("device") or ""
        return inspect_disk_linux(dev, main_path=d.get("path") or "") if dev.startswith("/dev/") else []
    except Exception:
        return []
