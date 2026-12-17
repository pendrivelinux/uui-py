"""
uui_engine/winnative.py - PowerShell-free Windows disk identity + partition layout.

Ported from YUMI Py's "native identity" code. Everything the target guard
needs from a physical disk is read straight through a query handle with a few
IOCTLs - no PowerShell/WMI process (faster, and it keeps working where
PowerShell is restricted or slow):

  IOCTL_STORAGE_GET_DEVICE_NUMBER   drive letter  -> physical disk number
  IOCTL_STORAGE_QUERY_PROPERTY      model / serial / bus type
  IOCTL_DISK_GET_LENGTH_INFO        exact size in bytes
  IOCTL_DISK_GET_DRIVE_LAYOUT_EX    partition table (+ MBR signature / GPT GUID)

If any step fails (e.g. the PhysicalDrive handle can't be opened without
Administrator) callers fall back to the PowerShell/WMI query in drives.py, and
fingerprints remember which source they came from ("src") so the two are never
compared field-for-field (see guard.fingerprint_mismatch).

Importable on every platform: ctypes/windll is only touched inside functions
that are called on Windows. The parsers are pure functions so they can be unit
tested without hardware.
"""

from __future__ import annotations

import struct
import sys
import uuid
from typing import List, Optional, Tuple

IS_WINDOWS = sys.platform.startswith("win")

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_RW = 0x00000003
_OPEN_EXISTING = 3

IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
IOCTL_DISK_GET_DRIVE_LAYOUT_EX = 0x00070050
IOCTL_DISK_GET_PARTITION_INFO_EX = 0x00070048

# STORAGE_DEVICE_NUMBER.DeviceType values we care about. A CD/DVD drive (or an
# ISO that Explorer mounted) answers IOCTL_STORAGE_GET_DEVICE_NUMBER too, with
# DeviceNumber 0 for the first one - which is NOT physical disk 0.
FILE_DEVICE_CD_ROM = 0x02
FILE_DEVICE_DISK = 0x07
FILE_DEVICE_DVD = 0x33

NATIVE_IDENTITY = True      # False: always use the PowerShell/WMI query

# STORAGE_BUS_TYPE (winioctl.h / MSFT_Disk.BusType share these numbers)
BUS_NAMES = {
    1: "SCSI", 2: "ATAPI", 3: "ATA", 4: "1394", 5: "SSA", 6: "Fibre Channel",
    7: "USB", 8: "RAID", 9: "iSCSI", 10: "SAS", 11: "SATA", 12: "SD", 13: "MMC",
    14: "Virtual", 15: "File-backed virtual", 16: "Storage Spaces", 17: "NVMe",
    18: "SCM", 19: "UFS",
}


def bus_name(code) -> str:
    try:
        return BUS_NAMES.get(int(code), "")
    except (TypeError, ValueError):
        return ""


# ── Pure parsers (testable anywhere) ─────────────────────────────────────

def parse_drive_layout_ex(buf: Optional[bytes]) -> Optional[dict]:
    """Parse DRIVE_LAYOUT_INFORMATION_EX. Header = style(4), count(4), a
    40-byte union (MBR signature | GPT disk GUID + usable range), then `count`
    PARTITION_INFORMATION_EX entries of 144 bytes whose StartingOffset /
    PartitionLength sit at +8 / +16. None for anything that doesn't look
    right - callers treat that as "layout unknown"."""
    if buf is None or len(buf) < 48:
        return None
    style, count = struct.unpack_from("<II", buf, 0)
    if style > 2 or count > 4096:
        return None
    signature = ""
    if style == 0:
        sig = struct.unpack_from("<I", buf, 8)[0]
        signature = f"{sig:08x}" if sig else ""
    elif style == 1:
        signature = str(uuid.UUID(bytes_le=bytes(buf[8:24]))).lower()
    parts: List[Tuple[int, int]] = []
    off = 48
    for _ in range(count):
        if off + 144 > len(buf):
            return None                       # truncated: can't trust any of it
        start, length = struct.unpack_from("<qq", buf, off + 8)
        if start < 0 or length < 0:
            return None
        if length > 0:                        # MBR reports 4 slots even if unused
            parts.append((start, length))
        off += 144
    return {"style": style, "signature": signature, "partitions": sorted(parts)}


def parse_storage_descriptor(out: Optional[bytes]) -> Optional[dict]:
    """Parse a STORAGE_DEVICE_DESCRIPTOR into model/serial/bus."""
    if not out or len(out) < 36:
        return None
    try:
        (_version, _size, _dtype, _dmod, removable, _cmdq,
         vendor_off, product_off, _rev_off, serial_off,
         bus_type, _raw_len) = struct.unpack("<IIBBBBIIIIII", out[:36])
    except struct.error:
        return None

    def _cstr_at(offset):
        if not offset or offset >= len(out):
            return ""
        end = out.find(b"\x00", offset)
        if end == -1:
            end = len(out)
        return out[offset:end].decode("ascii", "replace").strip()

    return {
        "model": f"{_cstr_at(vendor_off)} {_cstr_at(product_off)}".strip(),
        "serial": _cstr_at(serial_off),
        "interface": BUS_NAMES.get(bus_type, f"Bus type {bus_type}"),
        "bus_code": bus_type,
        "removable": bool(removable),
    }


# ── Win32 handle (Windows only) ──────────────────────────────────────────

class RawHandle:
    """Minimal CreateFileW/DeviceIoControl wrapper for \\\\.\\PhysicalDriveN and
    \\\\.\\<letter>: paths. Read-only by default (access 0 is enough for the
    metadata IOCTLs, but PhysicalDrive layout needs read access)."""

    def __init__(self, path: str, writable: bool = False, access: Optional[int] = None):
        import ctypes
        from ctypes import wintypes
        self._ct, self._wt = ctypes, wintypes
        k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.HANDLE]
        k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                      wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                      ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        if access is None:
            access = _GENERIC_READ | (_GENERIC_WRITE if writable else 0)
        h = k.CreateFileW(path, access, _FILE_SHARE_RW, None, _OPEN_EXISTING, 0x80, None)
        if h is None or h == wintypes.HANDLE(-1).value:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateFile failed for {path}: {ctypes.FormatError(err)}")
        self._h = h

    def ioctl_buffered(self, code: int, in_bytes: bytes, out_size: int) -> bytes:
        ct, wt = self._ct, self._wt
        in_buf = (ct.c_char * len(in_bytes)).from_buffer_copy(in_bytes) if in_bytes else None
        out_buf = ct.create_string_buffer(out_size) if out_size else None
        got = wt.DWORD(0)
        if not self._k.DeviceIoControl(self._h, code, in_buf, len(in_bytes) if in_bytes else 0,
                                       out_buf, out_size, ct.byref(got), None):
            err = ct.get_last_error()
            raise OSError(err, f"DeviceIoControl(0x{code:X}) failed: {ct.FormatError(err)}")
        return out_buf.raw[:got.value] if out_buf is not None else b""

    def close(self):
        if getattr(self, "_h", None):
            self._k.CloseHandle(self._h)
            self._h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ── Queries through an open handle ───────────────────────────────────────

def handle_query_length(h) -> Optional[int]:
    try:
        out = h.ioctl_buffered(IOCTL_DISK_GET_LENGTH_INFO, b"", 8)
        return struct.unpack("<q", out[:8])[0] if len(out) >= 8 else None
    except OSError:
        return None


def handle_query_identity(h) -> Optional[dict]:
    try:
        # STORAGE_PROPERTY_QUERY{ PropertyId=StorageDeviceProperty, QueryType=Standard }
        out = h.ioctl_buffered(IOCTL_STORAGE_QUERY_PROPERTY, struct.pack("<II", 0, 0), 4096)
    except OSError:
        return None
    return parse_storage_descriptor(out)


def handle_query_layout(h) -> Optional[dict]:
    for size in (64 * 1024, 1024 * 1024):
        try:
            out = h.ioctl_buffered(IOCTL_DISK_GET_DRIVE_LAYOUT_EX, b"", size)
        except OSError as exc:
            if getattr(exc, "errno", None) in (122, 234):     # buffer too small: retry larger
                continue
            return None
        return parse_drive_layout_ex(out)
    return None


def letter_device_number(letter: str, opener=None) -> Optional[Tuple[int, int, int]]:
    """(device_type, device_number, partition_number) for one drive letter,
    straight from the volume, or None if it can't be read."""
    if not IS_WINDOWS and opener is None:
        return None
    ch = (letter or "").strip()[:1]
    if not ch.isalpha():
        return None
    opener = opener or (lambda p: RawHandle(p, access=0))
    try:
        with opener(f"\\\\.\\{ch.upper()}:") as h:
            out = h.ioctl_buffered(IOCTL_STORAGE_GET_DEVICE_NUMBER, b"", 12)
    except Exception:
        return None
    if len(out) < 12:
        return None
    return struct.unpack("<III", out[:12])


def letter_disk_num(letter: str, opener=None) -> str:
    """Physical disk number behind one drive letter ("E:" / "E:\\"), straight
    from the volume - no PowerShell/wmic. "" if it can't be determined, and ""
    for anything that isn't a disk: a CD/DVD drive or a mounted ISO reports
    device number 0 too, and must never be mistaken for Disk 0."""
    num = letter_device_number(letter, opener)
    if num is None or num[0] != FILE_DEVICE_DISK:
        return ""
    return str(num[1])


def letter_partition_info(letter: str, opener=None) -> Optional[dict]:
    """{"disk", "partition", "offset", "length"} of the volume behind a drive
    letter (IOCTL_STORAGE_GET_DEVICE_NUMBER + IOCTL_DISK_GET_PARTITION_INFO_EX),
    or None if it isn't a disk volume or can't be read. Used after Prepare to
    pick the data partition by where it sits on the disk, not by its letter."""
    if not IS_WINDOWS and opener is None:
        return None
    ch = (letter or "").strip()[:1]
    if not ch.isalpha():
        return None
    opener = opener or (lambda p: RawHandle(p, access=0))
    try:
        with opener(f"\\\\.\\{ch.upper()}:") as h:
            num = h.ioctl_buffered(IOCTL_STORAGE_GET_DEVICE_NUMBER, b"", 12)
            info = h.ioctl_buffered(IOCTL_DISK_GET_PARTITION_INFO_EX, b"", 144)
    except Exception:
        return None
    if len(num) < 12 or len(info) < 32:
        return None
    dtype, disk, part = struct.unpack("<III", num[:12])
    if dtype != FILE_DEVICE_DISK:
        return None
    # PARTITION_INFORMATION_EX: PartitionStyle (DWORD) + 4 pad, StartingOffset,
    # PartitionLength (LARGE_INTEGER each), PartitionNumber (DWORD).
    offset, length = struct.unpack("<qq", info[8:24])
    return {"disk": int(disk), "partition": int(part), "offset": int(offset),
            "length": int(length)}


def identity_native(disk_num, opener=None) -> Optional[dict]:
    """Same shape as drives._parse_win_disk_json() (plus src="native"), read
    through a read-only handle to \\\\.\\PhysicalDriveN. None if anything
    essential (identity, length) can't be read. is_boot/is_system are None
    here - the protection check gets those from the system/script drive's
    disk number instead."""
    if not NATIVE_IDENTITY or (not IS_WINDOWS and opener is None):
        return None
    opener = opener or (lambda p: RawHandle(p, writable=False))
    try:
        with opener(f"\\\\.\\PhysicalDrive{int(disk_num)}") as h:
            ident = handle_query_identity(h)
            length = handle_query_length(h)
            layout = handle_query_layout(h)
    except Exception:
        return None
    if ident is None or not length or length <= 0:
        return None
    return {
        "model": ident.get("model") or "",
        "serial": ident.get("serial") or "",
        "size_gb": round(length / 1024 ** 3, 1),
        "size_bytes": int(length),
        "interface": ident.get("interface") or "",
        "partitions": (len(layout["partitions"]) if layout else None),
        "bus": bus_name(ident.get("bus_code")) or (ident.get("interface") or ""),
        "signature": (layout["signature"] if layout else ""),
        "is_boot": None,
        "is_system": None,
        "src": "native",
    }


def partition_layout(disk_num, opener=None) -> Optional[List[Tuple[int, int]]]:
    """Sorted (start_byte, length_bytes) of every partition on a physical disk,
    or None if it can't be read."""
    if not IS_WINDOWS and opener is None:
        return None
    opener = opener or (lambda p: RawHandle(p, writable=False))
    try:
        with opener(f"\\\\.\\PhysicalDrive{int(disk_num)}") as h:
            layout = handle_query_layout(h)
    except Exception:
        return None
    return list(layout["partitions"]) if layout else None
