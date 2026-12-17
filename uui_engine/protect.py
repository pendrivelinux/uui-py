"""
uui_engine/protect.py - never erase (or update) the drive the system is
running from.

Ported from YUMI Py's drive-protection code. It matters more once a
PendriveLinux OS image has been installed after Ventoy's partitions: that
OS boots from the very drive UUI-Py would otherwise offer to wipe, and it
may well have UUI-Py running inside it.

Two protections, both reported as d["protected"] on a drive entry from
drives.list_drives():

  "running"  the physical disk(s) the running Linux system is built on -
             worked out from /proc/self/mountinfo, /sys and the kernel
             command line (see boot_backing_disks()). This also covers a
             system booted through Ventoy, and an OS whose root is a
             partition after Ventoy's.
  "marker"   a file named UUIDRV (written by Prepare / Update), YUMIDRV or
             APPND (written by "Install OS image"), or the same with .txt,
             in the drive's root. Delete the file to lift the protection.
             d["protected_by"] holds the file name found, and
             d["lock_only"] is True when it is a plain lock (UUIDRV /
             YUMIDRV) rather than the APPND file of an installed OS image.

Protected drives still work for adding/removing ISOs. Only erase-type
actions (Prepare/Format, Wipe Disk) are blocked - plus updating Ventoy when
the system is actually running from the drive.

This module deliberately imports nothing from the rest of uui_engine, so
drives.py can use it without a circular import.
"""

from __future__ import annotations
from .errlog import ignored

import os
import re
import sys
from typing import List, Optional, Tuple

# Label of the root partition of a PendriveLinux OS installed after
# Ventoy's partitions. Never the Ventoy data partition - drives.py's
# list_drives() skips it when picking which partition represents a disk.
OS_ROOT_LABEL = "PLX-ROOT"

DRIVE_LOCK_MARKERS = ("uuidrv", "uuidrv.txt", "yumidrv", "yumidrv.txt",
                      "appnd", "appnd.txt")
# The lock UUI-Py itself writes after a successful Prepare / Update. A bare lock has no
# other meaning. APPND is NOT used for it: that file is the OS Image state (title, image,
# boot default), and a bare one would make the OS Image tab report a broken install.
LOCK_MARKER_NAME = "UUIDRV"
LOCK_MARKER_TEXT = (
    "This file protects this drive from being erased by UUI-Python.\n"
    "While it is here, Prepare and Wipe Disk are turned off for this drive.\n"
    "Adding and removing ISOs and updating the bootloader still work.\n"
    "Delete this file if you really want to erase the drive.\n")
# Marker files that mean "an OS image is installed here" rather than a plain lock.
OS_IMAGE_MARKERS = ("appnd", "appnd.txt")

_PROC_MOUNTINFO = "/proc/self/mountinfo"
_SYS_CLASS_BLOCK = "/sys/class/block"
_SYS_DEV_BLOCK = "/sys/dev/block"
# Where live systems mount the medium they booted from (casper, live-boot,
# dracut, archiso, ...). Each one found is resolved down to its physical disk.
_LIVE_MEDIUM_MOUNTS = (
    "/cdrom", "/run/live/medium", "/lib/live/mount/medium", "/run/initramfs/live",
    "/run/archiso/bootmnt", "/run/miso/bootmnt", "/live/image", "/mnt/live",
    "/run/media/live", "/media/cdrom",
)
_PROC_CMDLINE = "/proc/cmdline"
_DEV_DISK = "/dev/disk"
# Kernel/initramfs options that name the device the system booted from.
_CMDLINE_BOOT_KEYS = ("root", "live-media", "live_media", "img_dev", "from", "bootfrom",
                      "iso_dev", "isodev", "cdroot", "root_dev", "livemedia")
_boot_disks_cache: Optional[frozenset] = None


def _unescape_mountinfo(field: str) -> str:
    """/proc mounts escape space, tab, newline and backslash as \\040 etc."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _read_mountinfo() -> List[dict]:
    mounts: List[dict] = []
    try:
        with open(_PROC_MOUNTINFO, encoding="utf-8", errors="replace") as f:
            for line in f:
                pre, sep, post = line.rstrip("\n").partition(" - ")
                if not sep:
                    continue
                a, b = pre.split(), post.split()
                if len(a) < 5 or len(b) < 2:
                    continue
                mounts.append({
                    "majmin": a[2], "mnt": _unescape_mountinfo(a[4]),
                    "fstype": b[0], "source": _unescape_mountinfo(b[1]),
                    "opts": " ".join(b[2:]),
                })
    except OSError:
        ignored()
    return mounts


def _dev_name_for_majmin(majmin: str) -> str:
    try:
        return os.path.basename(os.path.realpath(f"{_SYS_DEV_BLOCK}/{majmin}"))
    except OSError:
        return ""


def _dev_name_of_path(path: str) -> str:
    """Kernel name of the block device holding the filesystem `path` is on
    (e.g. 'sdb1'); '' if it has no ordinary block device (tmpfs, overlay...)."""
    try:
        st = os.stat(path)
        return _dev_name_for_majmin(f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}")
    except OSError:
        return ""


def resolve_disks(dev: str, seen: Optional[set] = None) -> set:
    """The physical disk name(s) (e.g. {'sdb'}) a block device ultimately
    lives on: follows device-mapper/RAID members ('slaves'), loop devices to
    the file backing them, and partitions to their parent disk."""
    seen = set() if seen is None else seen
    if not dev or dev in seen:
        return set()
    seen.add(dev)
    base = os.path.join(_SYS_CLASS_BLOCK, dev)
    if not os.path.isdir(base):
        return set()
    out: set = set()
    slaves = os.path.join(base, "slaves")
    if os.path.isdir(slaves):                     # dm-*, md*: what they are stacked on
        for name in os.listdir(slaves):
            out |= resolve_disks(name, seen)
        if out:
            return out
    backing = os.path.join(base, "loop", "backing_file")
    if os.path.exists(backing):                   # loopN: the disk holding its backing file
        try:
            with open(backing, encoding="utf-8", errors="replace") as f:
                out |= resolve_disks(_dev_name_of_path(f.read().strip()), seen)
        except OSError:
            ignored()
        return out
    if os.path.exists(os.path.join(base, "partition")):   # sdb1 -> sdb
        return {os.path.basename(os.path.dirname(os.path.realpath(base)))}
    return {dev}                                  # a whole disk


def _ventoy_mapper_disks() -> set:
    """Ventoy boots an ISO through a device-mapper device named "ventoy"
    stacked on the USB disk. If one exists, that disk is the one we booted
    from - no matter where (or whether) the distro mounted the medium."""
    out: set = set()
    try:
        for name in os.listdir(_SYS_CLASS_BLOCK):
            if not name.startswith("dm-"):
                continue
            try:
                with open(os.path.join(_SYS_CLASS_BLOCK, name, "dm", "name"),
                          encoding="utf-8", errors="replace") as f:
                    if f.read().strip().lower().startswith("ventoy"):
                        out |= resolve_disks(name)
            except OSError:
                continue
    except OSError:
        ignored()
    return out


def _cmdline_boot_disks() -> set:
    """Disks named by the kernel command line: root=/dev/sdb2,
    live-media=/dev/sdb1, root=live:UUID=..., LABEL=..., img_dev=..., etc."""
    out: set = set()
    try:
        with open(_PROC_CMDLINE, encoding="utf-8", errors="replace") as f:
            tokens = f.read().split()
    except OSError:
        return out
    for tok in tokens:
        key, sep, val = tok.partition("=")
        if not sep or key.lower() not in _CMDLINE_BOOT_KEYS:
            continue
        val = re.sub(r"^(live|block|cd|iso):", "", val, flags=re.IGNORECASE)
        dev = ""
        if val.startswith("/dev/"):
            dev = os.path.basename(os.path.realpath(val))
        else:
            kind, _, ident = val.partition("=")
            sub = {"uuid": "by-uuid", "label": "by-label", "partuuid": "by-partuuid",
                   "partlabel": "by-partlabel", "cdlabel": "by-label"}.get(kind.lower())
            if sub and ident:
                link = os.path.join(_DEV_DISK, sub, ident.replace("/", "\\x2f"))
                if os.path.exists(link):
                    dev = os.path.basename(os.path.realpath(link))
        if dev:
            out |= resolve_disks(dev)
    return out


def boot_backing_disks() -> frozenset:
    """Physical disks the running Linux system depends on (computed once; it
    can't change while we run): whatever holds /, the live boot medium if
    there is one, and - for an overlay/aufs root - the images and
    persistence files it is assembled from. Empty on non-Linux."""
    global _boot_disks_cache
    if _boot_disks_cache is not None:
        return _boot_disks_cache
    disks: set = set()
    if sys.platform.startswith("linux"):
        try:
            mounts = _read_mountinfo()
            mnt_by_path = sorted(mounts, key=lambda m: len(m["mnt"]), reverse=True)

            def _mount_holding(path: str) -> Optional[dict]:
                for m in mnt_by_path:
                    mp = m["mnt"].rstrip("/")
                    if path == m["mnt"] or path.startswith(mp + "/"):
                        return m
                return None

            def _add_mount(m: dict) -> None:
                # The major:minor in mountinfo is exact; the source path is
                # only a fallback (it can be a /dev/mapper/... symlink).
                found = resolve_disks(_dev_name_for_majmin(m["majmin"]))
                if not found and m["source"].startswith("/dev/"):
                    found = resolve_disks(os.path.basename(os.path.realpath(m["source"])))
                disks.update(found)

            for m in mounts:
                # The live medium of an ISO boot (e.g. through Ventoy) is an
                # iso9660/udf filesystem wherever the distro chose to mount it.
                if (m["mnt"] == "/" or m["mnt"] in _LIVE_MEDIUM_MOUNTS
                        or m["fstype"] in ("iso9660", "udf")):
                    _add_mount(m)
                if m["mnt"] == "/":
                    # overlay/aufs root: lowerdir=/a:/b, upperdir=..., br:/a=rw:/b=ro
                    for path in re.findall(r"(/[^:,=\s]*)", m["opts"]):
                        other = _mount_holding(path)
                        if other and other["mnt"] != "/":
                            _add_mount(other)
            disks |= _ventoy_mapper_disks()
            disks |= _cmdline_boot_disks()
        except Exception:
            ignored()
    _boot_disks_cache = frozenset(d for d in disks if d)
    return _boot_disks_cache


def device_is_boot_backing(device: str) -> bool:
    """True if `device` (a /dev/... path of a disk or partition) is on a disk
    the running system depends on."""
    if not device or not sys.platform.startswith("linux"):
        return False
    name = os.path.basename(os.path.realpath(device)) if device.startswith("/dev/") else device
    return bool(resolve_disks(name) & boot_backing_disks())


def lock_marker_name(root: str) -> Optional[str]:
    """Name of the protection marker file in `root` (the drive's main
    partition, mounted), or None. If the drive has an installed-OS-image
    marker (APPND) as well as a plain lock (UUIDRV / YUMIDRV), the APPND name
    is returned: the drive is still described as holding an OS image."""
    found: Optional[str] = None
    try:
        with os.scandir(root) as it:
            for e in it:
                if e.name.lower() in DRIVE_LOCK_MARKERS:
                    if is_os_image_marker(e.name):
                        return e.name
                    found = found or e.name
    except OSError:
        ignored()
    return found


def has_lock_marker(root: str) -> bool:
    return lock_marker_name(root) is not None


def is_os_image_marker(name: Optional[str]) -> bool:
    """True for the APPND file of an installed OS image, False for a plain lock."""
    return bool(name) and name.lower() in OS_IMAGE_MARKERS


def write_lock_marker(root: str) -> Tuple[str, str]:
    """Protect the drive whose main partition is mounted at `root` by writing a UUIDRV
    file - unless a marker of any kind (UUIDRV, YUMIDRV, APPND) is already there.

    Returns (state, detail): "exists" (detail = the file already present), "written"
    (detail = the path) or "failed" (detail = why). Never raises: the callers treat a
    failure as a warning, because the Prepare / Update itself did succeed."""
    try:
        found = lock_marker_name(root)
        if found:
            return "exists", found
        path = os.path.join(root, LOCK_MARKER_NAME)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(LOCK_MARKER_TEXT)
        return "written", path
    except OSError as e:
        return "failed", str(e)


def annotate(drive_list: List[dict]) -> None:
    """Sets d["protected"] to "running" or "marker" on the drives that
    qualify (see the module docstring); d["protected_by"] names the marker
    file for "marker"."""
    boot = boot_backing_disks()
    for d in drive_list:
        if "error" in d or d.get("protected"):
            continue
        dev = d.get("device") or ""
        if boot and dev.startswith("/dev/") and resolve_disks(os.path.basename(dev)) & boot:
            d["protected"] = "running"
            continue
        path = d.get("path") or ""
        if path:
            name = lock_marker_name(path)
            if name:
                d["protected"] = "marker"
                d["protected_by"] = name
                d["lock_only"] = not is_os_image_marker(name)
